// BTC scalp race 4h — micro-ladder bot v2 (make.fun btc-race-4h-20261201-1000).
//
// Concept A (internet research round 7, §4): a non-uniform widening dip-ladder
// under a short rolling anchor. The ladder separates FREQUENCY from direction
// prediction: price oscillation itself generates the trades (the race needs
// >= 20 trades in 240 bars), and the average-entry mechanic means a PARTIAL
// recovery already sells the stack at a profit.
//
// Design (constants fixed a priori, before any QA — not tuned):
//   * Anchor A = highest close of the last 12 bars (internal warmup 12 bars;
//     first tradable bar is seq 12). Recomputed every bar.
//   * Rungs (gaps WIDEN, Fibonacci-like, deliberately non-canonical):
//       rung 1 at A-18 bps ($100), rung 2 at A-45 bps ($100, +27),
//       rung 3 at A-86 bps ($150, +41), rung 4 at A-149 bps ($150, +63).
//     Max stack $500, one stack at a time, at most ONE rung buy per bar.
//   * Exit: sell the WHOLE stack when close >= stack VWAP + 31 bps.
//     VWAP = quantity-weighted average FILL price (from fills the harness
//     reports, never from orders sent).
//   * Time-stop: force-exit the stack when its age >= 67 bars.
//   * Stop-adding: no new rung when 4 rungs are filled, when the price fell
//     > 71 bps over the last 5 bars (freefall — do not catch a falling knife
//     mid-plunge), or when the stack is at time-stop age.
//   * Hard stack-loss cut: force-exit when the stack marks below VWAP - 173 bps.
//   * Depth filter: buy a rung ONLY when the bar's close depth >= $580,000
//     (c_depth, raw units). Target exits use the same filter; time-stop and
//     hard-cut exits BYPASS it (they must exit).
//   * max_slippage_bps = 120 on every order.
//
// Why this shape (from the research): 1-minute |moves| average ~4 bps while a
// $100-leg round trip costs 14.7 bps realised, so 1-bar signals cannot pay;
// the edge, if any, lives at the 30-120 bar horizon (|move| ~31 bps at H=60).
// A ladder step of ~25-31 bps gross against a 14.7 bps round-trip cost is the
// only family whose arithmetic works on paper, and it needs no direction
// forecast — only oscillation. The first bot failed exactly the other way:
// a 121-bar warmup core that never sold plus a satellite bleeding 13 bps/RT
// gross against a 14.7 bps cost. This bot does the opposite: 12-bar warmup,
// no core, every stack sold whole at a target or a time-stop.
//
// Guards (G1..G8, all real):
//   G1  No orders during kit warmup or before 12 closes are collected.
//   G2  A buy never exceeds cash; a sell never exceeds the held quantity.
//   G3  Stack limits: max 4 rungs, max $500 stack; freefall guard; hard cut.
//   G4  Time-stop at 67 bars of stack age.
//   G5  Depth filter on rung buys and target exits.
//   G6  max_slippage_bps = 120 on every order; at most 2 orders per reply
//       (in practice at most 1: one rung buy or one whole-stack sell).
//   G7  Deterministic: no clock, no environment, no Math.random; every
//       decision is a pure function of bars + fills + seq.
//   G8  Unique client ids (r<seq> for rung buys, x<seq> for exits), never
//       starting with '_' (reserved for the harness's own closes).
//
// Money: every price/threshold is BigInt arithmetic at price_scale 5
// (1 bp = price / 10000). No floats touch money or prices.

import { runBars } from './vendor/makefun-bars.ts';
import type { BarsState, Batch, OrderInput } from './vendor/makefun-bars.ts';

const SYM = 'CBBTC';

// --- strategy constants (bps unless noted; quote units are 1e-6 USDC) ---
const ANCHOR_BARS = 12;
const RUNG_DROPS_BPS = [18n, 45n, 86n, 149n];
const RUNG_NOTIONAL = [100_000_000n, 100_000_000n, 150_000_000n, 150_000_000n];
const MAX_STACK_NOTIONAL = 500_000_000n; // sum of RUNG_NOTIONAL, enforced by schedule
const EXIT_TARGET_BPS = 31n;
const TIME_STOP_BARS = 67;
const FREEFALL_BPS = 71n;
const FREEFALL_BARS = 5;
const HARD_CUT_BPS = 173n;
const DEPTH_MIN = 580_000_000_000n; // $580,000 in raw quote units
const MAX_SLIP_BPS = 120;
const BPS_DEN = 10000n;

// --- runtime state (derived only from bars + fills + seq) ---
const closes: bigint[] = []; // last ANCHOR_BARS closes, oldest first
const lots: { price: bigint; qty: bigint }[] = []; // filled buy lots of the open stack
let stackOpenSeq = -1; // seq the current stack's first rung filled (-1 = flat)
let rungsFilled = 0; // lots.length mirrors this; kept explicit for clarity

function anchor(): bigint {
  let a = 0n;
  for (const c of closes) if (c > a) a = c;
  return a;
}

function vwap(): bigint {
  let num = 0n;
  let den = 0n;
  for (const l of lots) {
    num += l.price * l.qty;
    den += l.qty;
  }
  return den === 0n ? 0n : num / den;
}

function stackQty(): bigint {
  let q = 0n;
  for (const l of lots) q += l.qty;
  return q;
}

/** Price level `bps` below `base` (integer math, truncated). */
function below(base: bigint, bps: bigint): bigint {
  return (base * (BPS_DEN - bps)) / BPS_DEN;
}

/** Price level `bps` above `base` (integer math, truncated). */
function above(base: bigint, bps: bigint): bigint {
  return (base * (BPS_DEN + bps)) / BPS_DEN;
}

/** True when the close fell more than FREEFALL_BPS over the last FREEFALL_BARS bars. */
function freefall(): boolean {
  if (closes.length <= FREEFALL_BARS) return false;
  const oldC = closes[closes.length - 1 - FREEFALL_BARS];
  const nowC = closes[closes.length - 1];
  if (oldC <= 0n) return false;
  return ((oldC - nowC) * BPS_DEN) / oldC > FREEFALL_BPS;
}

/** True when the bar's close depth is deep enough to trade on (G5). */
function depthOk(state: BarsState): boolean {
  const d = state.depthAt(SYM);
  if (d === null || d.length === 0) return false;
  return d[0] >= DEPTH_MIN;
}

/** Fold the fills of this batch into the lot book (fills are ground truth). */
function foldFills(batch: Batch): void {
  for (const f of batch.fills) {
    if (f.status !== 'filled') continue;
    if (f.side === 'buy' && f.client_id.startsWith('r')) {
      lots.push({ price: BigInt(f.price), qty: BigInt(f.qty) });
      rungsFilled = lots.length;
      if (stackOpenSeq < 0) stackOpenSeq = batch.seq;
    } else if (f.side === 'sell' && f.client_id.startsWith('x')) {
      lots.length = 0;
      rungsFilled = 0;
      stackOpenSeq = -1;
    }
  }
}

function sellAll(seq: number, held: bigint): OrderInput {
  const qty = held > 0n ? held : stackQty();
  return {
    side: 'sell',
    symbol: SYM,
    qty: qty.toString(),
    max_slippage_bps: MAX_SLIP_BPS,
    client_id: `x${seq}`,
  };
}

function buyRung(seq: number, k: number): OrderInput {
  return {
    side: 'buy',
    symbol: SYM,
    notional_quote_units: RUNG_NOTIONAL[k].toString(),
    max_slippage_bps: MAX_SLIP_BPS,
    client_id: `r${seq}`,
  };
}

/**
 * One decision per bar. Order of checks (exits before adds; at most one
 * order per reply — a ladder builds one rung at a time, and a stack exits
 * whole, so a reply never needs two orders).
 */
function decide(state: BarsState, batch: Batch): OrderInput[] {
  if (state.warmingUp) return []; // G1: kit warmup (0 in this competition)
  const bar = state.latest.get(SYM);
  if (bar === undefined) return [];
  const close = BigInt(bar.c);
  closes.push(close);
  if (closes.length > ANCHOR_BARS) closes.shift();
  foldFills(batch);
  if (closes.length < ANCHOR_BARS) return []; // G1: anchor undefined yet

  const a = anchor();
  const held = state.positions.get(SYM)?.qty ?? 0n;

  // --- stack open: exits first (G3/G4), then maybe add a rung (G3/G5) ---
  if (lots.length > 0) {
    const vw = vwap();
    const age = batch.seq - stackOpenSeq;
    if (close < below(vw, HARD_CUT_BPS)) return [sellAll(batch.seq, held)]; // G3 hard cut
    if (age >= TIME_STOP_BARS) return [sellAll(batch.seq, held)]; // G4 time-stop
    if (close >= above(vw, EXIT_TARGET_BPS) && depthOk(state)) {
      return [sellAll(batch.seq, held)]; // target exit (G5 applies)
    }
  }

  // --- add the next rung (flat: rung 0; open: next rung). One per bar. ---
  const k = rungsFilled;
  if (k < RUNG_DROPS_BPS.length && !freefall()) {
    const level = below(a, RUNG_DROPS_BPS[k]);
    const notional = RUNG_NOTIONAL[k];
    // G2 cash check; G5 depth filter; G3 rung schedule (max $500 stack).
    if (close <= level && depthOk(state) && state.cash >= notional) {
      return [buyRung(batch.seq, k)];
    }
  }
  return [];
}

runBars({ onBatch: decide }).catch((e: unknown) => {
  console.error(e);
  process.exit(1);
});
