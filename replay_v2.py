#!/usr/bin/env python3
"""Replay driver for btc-race-4h-20261201-1000-v2 (bot kedua, konsep A).

COPY of diag/replay.py (ronda 4) with ONE change: the sell->buy lot prefix
mapping ({"x": "c", "y": "s"} -> {"x": "r"}) because bot v2 uses client ids
r<seq> for rung buys and x<seq> for exits (single stack, one prefix). All
fill math (Pool, buy_fill, sell_fill, decision checks, flatten) is
byte-identical to the validated original; the original reproduces bot-1
grade-local EXACT (+26.285626 / 61 trades / DD 0.007151 / fees 2.971122).

Re-implements the kit harness fill/decision math EXACTLY from the harness
source (diag/harness-src/sim/bars/engine.ts: BarsPool, barsBuyFill,
barsSellFill, barsValue, decision checks, resolve, flatten), so per-bar
equity series and per-trade PnL can be measured. The bot code is NEVER
modified; the driver only feeds it hello/batch/done via NDJSON stdin/stdout
and applies the harness rules to its replies.

Validation target (grade-local, kit CLI --driver process):
  bot @ 4da2718: net PnL +26.285626, 61 trades, max DD 0.007151269,
                 fees 2.971122, fee2x 23.298778, 0 rejected
  buy-and-hold:  net PnL +25.315108, 1 trade, max DD 0.033054878,
                 fees 0.810291, fee2x 24.496038
If this driver does not reproduce those numbers exactly, its measurements
are NOT trustworthy and the mismatch must be debugged, not papered over.

Usage:
  python3 replay.py --bars <start> <count> --warmup <n> --bot <dir> --out <json>
  python3 replay.py --bars 0 1440 --warmup 0 --bot <dir> --out diag/run-bot-full.json
  python3 replay.py --bnh --bars 0 1440 --warmup 0 --out diag/run-bnh-full.json
"""
import argparse
import gzip
import hashlib
import json
import os
import subprocess
import sys

BPS = 10000
FEE_BPS = 4
SLIP_BPS = 2
MIN_NOTIONAL = 100_000_000
CAPITAL = 1_000_000_000
MAX_ORDERS = 16
MAX_WEIGHT_BPS = 10000
MAX_OPEN_POSITIONS = 1
STEP_MS = 60000

KIT = os.path.expanduser(
    "~/workspace/makefun-2026-11-16/btc-race-4h-20261201-1000-kit")
BARS_GZ = os.path.join(KIT, "dataset/bars/CBBTC.ndjson.gz")


def bars_value(q, p):
    """quote units of qty q at price p (quote 6, qty 8, price 5)."""
    return (q * p * 10**6) // 10**13


class Pool:
    """Single-hop constant-product pool, exact bigint math (engine.ts)."""

    def __init__(self, depth):
        d = depth * 10**6
        self.yn, self.yd, self.kn, self.kd = d, 1, d * d, 1
        self.unit = 10**6

    def _clone(self, yn, yd):
        p = Pool.__new__(Pool)
        p.yn, p.yd, p.kn, p.kd, p.unit = yn, yd, self.kn, self.kd, self.unit
        return p

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        return num, den, self._clone(yn2, self.yd)

    def sell(self, value):
        t = self.kn * self.yd + value * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        return num, den, self._clone(self.kn * self.yn, t)


def buy_fill(notional, open_px, pool):
    spend = (notional * (BPS - FEE_BPS)) // BPS
    num, den, after = pool.buy(spend)
    price = (open_px * (BPS + SLIP_BPS) * num) // (BPS * den)
    qty = (spend * 10**(8 + 5)) // (price * 10**6)
    return {"price": price, "spend": spend, "fee": notional - spend,
            "qty": qty, "after": after}


def sell_fill(qty, open_px, pool):
    num, den, after = pool.sell(bars_value(qty, open_px))
    slipped = (open_px * (BPS - SLIP_BPS) * den) // (BPS * num)
    price = slipped if slipped >= 1 else 1
    gross = bars_value(qty, price)
    proceeds = (gross * (BPS - FEE_BPS)) // BPS
    return {"price": price, "gross": gross, "fee": gross - proceeds,
            "proceeds": proceeds, "after": after}


def load_bars():
    bars = []
    with gzip.open(BARS_GZ, "rt") as f:
        for line in f:
            b = json.loads(line)
            bars.append({
                "t": int(b["t"]),
                "o": int(b["o"]), "h": int(b["h"]),
                "l": int(b["l"]), "c": int(b["c"]),
                "o_depth": [int(x) for x in b["o_depth"]],
                "c_depth": [int(x) for x in b["c_depth"]],
            })
    return bars


class BotProc:
    """A bot subprocess speaking agent-fun/bars-replay/v1 over NDJSON."""

    def __init__(self, bot_dir):
        self.proc = subprocess.Popen(
            ["node", "main.ts"], cwd=bot_dir,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1)
        self.replies = []  # raw reply lines, for determinism hashing

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def reply(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("bot exited early / closed stdout")
        self.replies.append(line.rstrip("\n"))
        return json.loads(line)

    def close(self):
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        self.proc.wait(timeout=30)


def run_window(stream, warmup, decider, seed="1"):
    """stream: full bar list (warmup bars first, then scored bars).
    decider: callable(batch_msg) -> list of order dicts.
    Returns dict with per-bar rows, fills, trades (FIFO lots), meta."""
    n = len(stream)
    assert 0 <= warmup < n
    cash = CAPITAL
    qty = 0
    cost = 0  # cost basis of held qty (quote units)
    peak_equity = 0
    trades = 0
    fees_total = 0
    pending = []       # orders awaiting fill at next bar's open
    undelivered = []   # fills to deliver in the next batch
    used_ids = set()
    rows = []
    fills_log = []
    lots = {}   # FIFO lots per sub-position prefix ('c'/'s' bot, 'b' B&H)
    trades_log = []             # realized round trips (incl. flatten, flagged)
    rejected = []
    replies_hash = hashlib.sha256()

    def equity_at(close_px):
        return cash + bars_value(qty, close_px)

    def close_lots(prefix, sell_qty, proceeds, fill_bar, flatten):
        """Match a sell against FIFO lots of one prefix; record trades."""
        remaining = sell_qty
        allocated = 0
        q = lots[prefix]
        while remaining > 0 and q:
            lot = q[0]
            take = min(lot["qty"], remaining)
            share = (proceeds * take) // sell_qty
            if take == remaining:  # last lot takes the remainder (exact)
                share = proceeds - allocated
            cost_take = (lot["cost"] * take) // lot["qty"]
            trades_log.append({
                "prefix": prefix, "open_fill_bar": lot["open_fill_bar"],
                "close_fill_bar": fill_bar, "qty": take,
                "buy_cost": cost_take, "sell_proceeds": share,
                "pnl": share - cost_take, "flatten": flatten,
            })
            allocated += share
            lot["qty"] -= take
            lot["cost"] -= cost_take
            remaining -= take
            if lot["qty"] == 0:
                q.pop(0)

    for seq in range(n):
        bar = stream[seq]
        is_last = seq == n - 1
        # --- build + send batch (account AFTER fills at this bar's open) ---
        # Fills for pending orders resolve at THIS bar's open, before batch.
        new_fills = []
        if pending:
            pool = None
            for p in pending:
                if p["reject"] is not None:
                    f = {"client_id": p["order"]["client_id"], "symbol": "CBBTC",
                         "side": p["order"]["side"], "status": "rejected",
                         "reason": p["reject"], "decided_bar": p["decided_bar"],
                         "fill_bar": bar["t"], "price": "0", "qty": "0",
                         "notional_quote_units": "0", "fee_quote_units": "0"}
                    new_fills.append(f)
                    rejected.append(f)
                    continue
                if pool is None:
                    pool = Pool(bar["o_depth"][0])
                o = p["order"]
                if o["side"] == "buy":
                    fl = buy_fill(p["amount"], bar["o"], pool)
                    if fl["price"] * BPS > p["close"] * (BPS + int(o["max_slippage_bps"])):
                        f = {"client_id": o["client_id"], "symbol": "CBBTC",
                             "side": "buy", "status": "rejected",
                             "reason": "max_slippage", "decided_bar": p["decided_bar"],
                             "fill_bar": bar["t"], "price": "0", "qty": "0",
                             "notional_quote_units": "0", "fee_quote_units": "0"}
                        new_fills.append(f)
                        rejected.append(f)
                        continue
                    if fl["qty"] == 0:
                        f = {"client_id": o["client_id"], "symbol": "CBBTC",
                             "side": "buy", "status": "rejected",
                             "reason": "zero_amount", "decided_bar": p["decided_bar"],
                             "fill_bar": bar["t"], "price": "0", "qty": "0",
                             "notional_quote_units": "0", "fee_quote_units": "0"}
                        new_fills.append(f)
                        rejected.append(f)
                        continue
                    pool = fl["after"]
                    cash -= p["amount"]
                    assert cash >= 0, "cash went negative on buy"
                    if qty == 0:
                        pass
                    qty += fl["qty"]
                    cost += p["amount"]
                    trades += 1
                    fees_total += fl["fee"]
                    prefix = o["client_id"][0]
                    lots.setdefault(prefix, []).append(
                        {"qty": fl["qty"], "cost": p["amount"],
                         "open_fill_bar": bar["t"]})
                    new_fills.append({
                        "client_id": o["client_id"], "symbol": "CBBTC",
                        "side": "buy", "status": "filled", "reason": None,
                        "decided_bar": p["decided_bar"], "fill_bar": bar["t"],
                        "price": str(fl["price"]), "qty": str(fl["qty"]),
                        "notional_quote_units": str(p["amount"]),
                        "fee_quote_units": str(fl["fee"])})
                else:
                    fl = sell_fill(p["amount"], bar["o"], pool)
                    if fl["price"] * BPS < p["close"] * (BPS - int(o["max_slippage_bps"])):
                        f = {"client_id": o["client_id"], "symbol": "CBBTC",
                             "side": "sell", "status": "rejected",
                             "reason": "max_slippage", "decided_bar": p["decided_bar"],
                             "fill_bar": bar["t"], "price": "0", "qty": "0",
                             "notional_quote_units": "0", "fee_quote_units": "0"}
                        new_fills.append(f)
                        rejected.append(f)
                        continue
                    assert p["amount"] <= qty, "sell exceeds held qty"
                    pool = fl["after"]
                    cash += fl["proceeds"]
                    # Sell ids 'x'/'y' close buy lots 'c'/'s.
                    prefix = {"x": "r"}.get(o["client_id"][0], o["client_id"][0])
                    close_lots(prefix, p["amount"], fl["proceeds"], bar["t"], False)
                    cost = (cost * (qty - p["amount"])) // qty if qty else 0
                    qty -= p["amount"]
                    trades += 1
                    fees_total += fl["fee"]
                    new_fills.append({
                        "client_id": o["client_id"], "symbol": "CBBTC",
                        "side": "sell", "status": "filled", "reason": None,
                        "decided_bar": p["decided_bar"], "fill_bar": bar["t"],
                        "price": str(fl["price"]), "qty": str(p["amount"]),
                        "notional_quote_units": str(fl["proceeds"]),
                        "fee_quote_units": str(fl["fee"])})
            pending = []
        undelivered.extend(new_fills)
        fills_log.extend(new_fills)

        eq = equity_at(bar["c"])
        if eq > peak_equity:
            peak_equity = eq
        batch = {
            "type": "batch", "seq": seq, "t": bar["t"],
            "bars": [{"symbol": "CBBTC", "t": bar["t"],
                      "o": str(bar["o"]), "h": str(bar["h"]),
                      "l": str(bar["l"]), "c": str(bar["c"]), "v": None,
                      "o_depth": [str(x) for x in bar["o_depth"]],
                      "c_depth": [str(x) for x in bar["c_depth"]]}],
            "fills": undelivered,
            "account": {"cash_quote_units": str(cash),
                        "positions": ([{"symbol": "CBBTC", "qty": str(qty),
                                        "cost_quote_units": str(cost)}]
                                       if qty else []),
                        "equity_quote_units": str(eq)},
        }
        undelivered = []
        rows.append({"seq": seq, "t": bar["t"], "close": bar["c"],
                     "cash": cash, "qty": qty, "equity": eq,
                     "trades": trades, "fees": fees_total,
                     "warmup": seq < warmup})
        orders = decider(batch)
        if len(orders) > MAX_ORDERS:
            raise RuntimeError(f"reply has {len(orders)} orders > 16")
        # --- decision checks (engine order) ---
        buys_this = 0
        bought_this = 0
        sold_this = 0
        held_value = bars_value(qty, bar["c"])
        for idx, o in enumerate(orders):
            cid = o["client_id"]
            reject = None
            amount = 0
            if cid in used_ids:
                reject = "duplicate_client_id"
            elif o.get("symbol") != "CBBTC":
                reject = "not_in_universe"
            else:
                if o["side"] == "buy":
                    amount = int(o["notional_quote_units"])
                else:
                    amount = int(o["qty"])
                if amount == 0:
                    reject = "zero_amount"
                elif seq < warmup:
                    reject = "warmup"
                elif is_last:
                    reject = "after_end"
                elif o["side"] == "buy":
                    cash_left = cash - buys_this
                    if amount < MIN_NOTIONAL:
                        reject = "below_min_notional"
                    elif amount > cash_left:
                        reject = "insufficient_cash"
                    elif (held_value + bought_this + amount) * BPS > MAX_WEIGHT_BPS * eq:
                        reject = "max_weight"
                    if reject is None:
                        buys_this += amount
                        bought_this += amount
                else:
                    available = qty - sold_this
                    if amount > available:
                        reject = "insufficient_position"
                    elif amount != available and bars_value(amount, bar["c"]) < MIN_NOTIONAL:
                        reject = "below_min_notional"
                    if reject is None:
                        sold_this += amount
            used_ids.add(cid)
            pending.append({"order": o, "seq": seq, "index": idx,
                            "decided_bar": bar["t"], "fill_bar": bar["t"] + STEP_MS,
                            "reject": reject, "amount": amount, "close": bar["c"]})
    # --- end of window: flatten at last close (no max_slippage, no min) ---
    last = stream[-1]
    flatten_fill = None
    if qty > 0:
        pool = Pool(last["c_depth"][0])
        fl = sell_fill(qty, last["c"], pool)
        cash += fl["proceeds"]
        fees_total += fl["fee"]
        for prefix in list(lots.keys()):
            if lots[prefix]:
                close_lots(prefix, sum(l["qty"] for l in lots[prefix]),
                           fl["proceeds"] if prefix == "c" else 0, last["t"], True)
        # NOTE: proceeds split across prefixes is handled below (see fix).
        flatten_fill = {"client_id": "_flatten_0", "symbol": "CBBTC",
                        "side": "sell", "status": "filled", "reason": None,
                        "decided_bar": last["t"], "fill_bar": last["t"],
                        "price": str(fl["price"]), "qty": str(qty),
                        "notional_quote_units": str(fl["proceeds"]),
                        "fee_quote_units": str(fl["fee"])}
        qty = 0
        cost = 0
    final_equity = cash  # all cash after flatten
    max_dd = 0
    peak = 0
    for r in rows:
        if r["equity"] > peak:
            peak = r["equity"]
        dd = (peak - r["equity"]) / peak if peak else 0
        if dd > max_dd:
            max_dd = dd
    return {
        "rows": rows, "fills": fills_log, "trades_log": trades_log,
        "rejected": rejected, "flatten": flatten_fill,
        "final_cash": cash, "final_equity": final_equity,
        "net_pnl": cash - CAPITAL, "trades": trades, "fees": fees_total,
        "max_dd": max_dd, "n_bars": n, "warmup": warmup,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", nargs=2, type=int, required=True,
                    help="start count into the 1440-bar dev dataset (scored window)")
    ap.add_argument("--warmup", type=int, default=0,
                    help="warmup bars prepended before the scored window")
    ap.add_argument("--bot", default=None, help="bot dir (node main.ts)")
    ap.add_argument("--bnh", action="store_true", help="buy-and-hold baseline")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", default="1")
    args = ap.parse_args()

    bars = load_bars()
    start, count = args.bars
    if args.warmup:
        assert start >= args.warmup, "not enough bars before window for warmup"
        stream = bars[start - args.warmup: start + count]
    else:
        stream = bars[start: start + count]
    assert len(stream) == count + args.warmup, "window out of range"

    replies_hash = hashlib.sha256()

    if args.bnh:
        decided = [False]

        def decider(batch):
            if batch["seq"] < args.warmup or decided[0]:
                return []
            decided[0] = True
            return [{"side": "buy", "client_id": "b1", "symbol": "CBBTC",
                     "notional_quote_units": str(CAPITAL),
                     "max_slippage_bps": 10000}]
        result = run_window(stream, args.warmup, decider, args.seed)
    else:
        assert args.bot, "--bot required unless --bnh"
        bot = BotProc(args.bot)

        def decider(batch):
            if batch["seq"] == 0:
                hello = {"type": "hello", "protocol": "agent-fun/bars-replay/v1",
                         "seed": args.seed,
                         "symbols": [{"symbol": "CBBTC",
                                      "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                                      "price_scale": 5, "qty_scale": 8}],
                         "capital": {"quote": "USDC", "quote_scale": 6,
                                     "quote_units": str(CAPITAL)},
                         "bar_interval": "1m",
                         "first_close_ms": stream[0]["t"],
                         "caps": {"max_open_positions": 1, "max_orders_per_bar": 16,
                                  "max_weight_bps": 10000, "shorts": False,
                                  "leverage": False},
                         "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS,
                                  "min_notional_quote_units": str(MIN_NOTIONAL)},
                         "latency_bars": 1}
                if args.warmup:
                    hello["warmup_bars"] = args.warmup
                bot.send(hello)
            bot.send(batch)
            rep = bot.reply()
            replies_hash.update((json.dumps(rep, sort_keys=True) + "\n").encode())
            assert rep.get("type") == "reply" and rep.get("seq") == batch["seq"], \
                f"bad reply: {rep}"
            return rep.get("orders", [])

        result = run_window(stream, args.warmup, decider, args.seed)
        bot.send({"type": "done", "seq": len(stream),
                  "reason": "end_of_data",
                  "account": {"cash_quote_units": str(result["final_cash"]),
                              "positions": [],
                              "equity_quote_units": str(result["final_equity"])}})
        bot.close()
        result["replies_sha256"] = replies_hash.hexdigest()

    # Fix flatten proceeds split: close_lots was called per prefix with the
    # full proceeds for 'c' and 0 for 's' — recompute properly below.
    if result["flatten"] is not None:
        fl = result["flatten"]
        proceeds = int(fl["notional_quote_units"])
        # Rebuild flatten trade PnL: total realized from flatten = proceeds
        # minus cost of all lots closed by flatten. Recompute from trades_log.
        flat_trades = [t for t in result["trades_log"] if t["flatten"]]
        total_cost = sum(t["buy_cost"] for t in flat_trades)
        # Distribute proceeds pro-rata by buy_cost share is wrong; distribute
        # by qty share of the single flatten sell.
        total_qty = sum(t["qty"] for t in flat_trades)
        allocated = 0
        for i, t in enumerate(flat_trades):
            if i == len(flat_trades) - 1:
                share = proceeds - allocated
            else:
                share = (proceeds * t["qty"]) // total_qty
            allocated += share
            t["sell_proceeds"] = share
            t["pnl"] = share - t["buy_cost"]
    result["net_pnl_usd"] = result["net_pnl"] / 1e6
    result["fees_usd"] = result["fees"] / 1e6
    with open(args.out, "w") as f:
        json.dump(result, f)
    print(f"bars {start}+{count} warmup={args.warmup} "
          f"net_pnl={result['net_pnl_usd']:.6f} trades={result['trades']} "
          f"max_dd={result['max_dd']:.6f} fees={result['fees_usd']:.6f} "
          f"rejected={len(result['rejected'])} -> {args.out}")


if __name__ == "__main__":
    main()
