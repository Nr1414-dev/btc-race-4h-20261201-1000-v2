#!/usr/bin/env python3
"""QA sweep bot v2 (konsep A) — metode riset R7 §2.

Runs bot v2 + buy-and-hold on:
  - 6 x 240-bar windows of the dev kit (starts 0,240,...,1200)
  - 30 x 240-bar windows of external Coinbase data 22-27 Nov 2026
and measures, per window and per completed stack:
  - median gross per round trip (price-move capture, bps) vs 14.7 bps cost
  - % stacks completed (target exit) vs trapped (time-stop / hard-cut / flatten)
  - trades/window, PnL distribution, concentration of profit
  - eligibility (>=20 trades and DD<=25%)

Development data only (dev kit + external 22-27 Nov) — CONTAMINATED data,
used for development only, NOT for edge claims. Prospective window is
evaluated separately under prospective-protocol.txt.
"""
import json
import os
import statistics
import subprocess
import sys
from collections import defaultdict

V2 = os.path.expanduser("~/workspace/makefun-2026-11-16/btc-race-4h-20261201-1000-v2")
V1 = os.path.expanduser("~/workspace/makefun-2026-11-16/btc-race-4h-20261201-1000")
EXT_BARS = os.path.join(V1, "external/coinbase-btcusd-20261122-20261127-bars.jsonl")
OUT = os.path.join(V2, "qa-sweep-v2.json")


def run(cmd, out):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("FAILED:", " ".join(cmd), "\n", r.stdout[-2000:], r.stderr[-2000:])
        sys.exit(1)
    return json.load(open(out))


def bars_value(q, p):
    return (q * p * 10**6) // 10**13


def stack_stats(result):
    """Group trades_log by closing sell (close_fill_bar, flatten flag).
    Returns list of stacks with rungs, gross_usd, net_usd, cost_usd,
    gross_bps per lot (median), exit kind."""
    fills = result["fills"]
    buys = []  # FIFO queue of (price, qty)
    stacks = []
    cur = None
    for f in fills:
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            buys.append({"price": int(f["price"]), "qty": int(f["qty"]),
                         "fee": int(f["fee_quote_units"])})
        else:
            if f["client_id"].startswith("_flatten"):
                kind = "flatten"
            else:
                kind = "exit"
            sqty = int(f["qty"])
            gross_q = 0
            net_q = 0
            buy_fees = 0
            lots_n = 0
            gross_bps_list = []
            rem = sqty
            while rem > 0 and buys:
                lot = buys[0]
                take = min(lot["qty"], rem)
                # gross of this lot: (sell_price - buy_price) * qty
                gross_q += (int(f["price"]) - lot["price"]) * take * 10**6 // 10**13
                gross_bps_list.append((int(f["price"]) - lot["price"]) * 10000 // lot["price"])
                buy_fees += lot["fee"] * take // lot["qty"]
                lot["qty"] -= take
                rem -= take
                lots_n += 1
                if lot["qty"] == 0:
                    buys.pop(0)
            sell_fee = int(f["fee_quote_units"])
            # net from trades_log for this close (sum of matched lots)
            stacks.append({"kind": kind, "rungs": lots_n,
                           "gross_usd": gross_q / 1e6,
                           "gross_bps_median": statistics.median(gross_bps_list) if gross_bps_list else None,
                           "buy_fees_usd": buy_fees / 1e6,
                           "sell_fee_usd": sell_fee / 1e6,
                           "fill_bar": f["fill_bar"]})
    # net per stack from trades_log (authoritative, FIFO-matched by driver)
    tl = result["trades_log"]
    by_close = defaultdict(list)
    for t in tl:
        by_close[(t["close_fill_bar"], t["flatten"])].append(t)
    nets = []
    for s in stacks:
        key = (s["fill_bar"], s["kind"] == "flatten")
        entries = by_close.get(key, [])
        s["net_usd"] = sum(t["pnl"] for t in entries) / 1e6
        s["cost_usd"] = s["gross_usd"] - s["net_usd"]
        nets.append(s)
    return stacks


def main():
    windows = []
    # --- kit dev windows ---
    for i, start in enumerate(range(0, 1440, 240)):
        bot = run(["python3", "replay_v2.py", "--bars", str(start), "240",
                   "--warmup", "0", "--bot", ".",
                   "--out", f"/tmp/v2-kit-w{i}.json"], f"/tmp/v2-kit-w{i}.json")
        bnh = run(["python3", "replay_v2.py", "--bars", str(start), "240",
                   "--warmup", "0", "--bnh",
                   "--out", f"/tmp/v2-kit-bnh-w{i}.json"], f"/tmp/v2-kit-bnh-w{i}.json")
        windows.append(("kit", i, start, bot, bnh))
    # --- external windows ---
    for i, start in enumerate(range(0, 7200, 240)):
        bot = run(["python3", "replay_ext_v2.py", "--bars", str(start), "240",
                   "--warmup", "0", "--bot", ".", "--bars-file", EXT_BARS,
                   "--out", f"/tmp/v2-ext-w{i:02d}.json"], f"/tmp/v2-ext-w{i:02d}.json")
        bnh = run(["python3", "replay_ext_v2.py", "--bars", str(start), "240",
                   "--warmup", "0", "--bnh", "--bars-file", EXT_BARS,
                   "--out", f"/tmp/v2-ext-bnh-w{i:02d}.json"], f"/tmp/v2-ext-bnh-w{i:02d}.json")
        windows.append(("ext", i, start, bot, bnh))

    rows = []
    all_stacks = []
    for src, i, start, bot, bnh in windows:
        stacks = stack_stats(bot)
        for s in stacks:
            s["window"] = f"{src}{i}"
        all_stacks.extend(stacks)
        completed = [s for s in stacks if s["kind"] == "exit"]
        trapped = [s for s in stacks if s["kind"] == "flatten"]
        rows.append({
            "src": src, "w": i, "start": start,
            "bot_pnl": bot["net_pnl_usd"], "bot_trades": bot["trades"],
            "bot_dd": bot["max_dd"], "bot_fees": bot["fees_usd"],
            "bot_rejected": len(bot["rejected"]),
            "bnh_pnl": bnh["net_pnl_usd"],
            "diff": bot["net_pnl_usd"] - bnh["net_pnl_usd"],
            "eligible": bot["trades"] >= 20 and bot["max_dd"] <= 0.25,
            "stacks": len(stacks), "completed": len(completed),
            "flatten": len(trapped),
            "stack_net_median": statistics.median([s["net_usd"] for s in completed]) if completed else None,
            "stack_gross_bps_median": statistics.median([s["gross_bps_median"] for s in completed if s["gross_bps_median"] is not None]) if completed else None,
        })

    completed_all = [s for s in all_stacks if s["kind"] == "exit"]
    gross_bps = [s["gross_bps_median"] for s in completed_all if s["gross_bps_median"] is not None]
    nets = [s["net_usd"] for s in completed_all]
    summary = {
        "windows": rows,
        "n_windows": len(rows),
        "bot_pnl_positive": sum(1 for r in rows if r["bot_pnl"] > 0),
        "bot_pnl_median": statistics.median([r["bot_pnl"] for r in rows]),
        "bot_pnl_mean": statistics.mean([r["bot_pnl"] for r in rows]),
        "diff_positive": sum(1 for r in rows if r["diff"] > 0),
        "diff_median": statistics.median([r["diff"] for r in rows]),
        "eligible_windows": sum(1 for r in rows if r["eligible"]),
        "trades_ge20": sum(1 for r in rows if r["bot_trades"] >= 20),
        "trades_median": statistics.median([r["bot_trades"] for r in rows]),
        "stacks_total": len(all_stacks),
        "stacks_completed": len(completed_all),
        "stacks_flatten": len(all_stacks) - len(completed_all),
        "stack_gross_bps_median": statistics.median(gross_bps) if gross_bps else None,
        "stack_gross_bps_mean": statistics.mean(gross_bps) if gross_bps else None,
        "stack_net_median": statistics.median(nets) if nets else None,
        "stack_net_mean": statistics.mean(nets) if nets else None,
        "stack_net_total": sum(nets) if nets else 0,
        "stack_net_positive_share": (sum(1 for n in nets if n > 0) / len(nets)) if nets else None,
        "concentration_top10_gross_share": None,
    }
    # concentration: top 10% completed stacks by gross, share of positive gross
    pos_gross = sorted([s["gross_usd"] for s in completed_all if s["gross_usd"] > 0], reverse=True)
    if pos_gross:
        k = max(1, len(pos_gross) // 10)
        summary["concentration_top10_gross_share"] = sum(pos_gross[:k]) / sum(pos_gross)
    # full dev window (already run) for the dev gate
    dev = json.load(open("/tmp/v2-dev-full.json"))
    summary["dev_full"] = {"net_pnl": dev["net_pnl_usd"], "trades": dev["trades"],
                           "max_dd": dev["max_dd"], "fees": dev["fees_usd"],
                           "replies_sha256": dev["replies_sha256"]}
    json.dump(summary, open(OUT, "w"), indent=1)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
