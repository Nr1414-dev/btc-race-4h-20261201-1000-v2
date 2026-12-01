# BTC Scalp Race 4h — Micro-Ladder Bot v2

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Nr1414-dev/btc-race-4h-20261201-1000-v2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Nr1414-dev/btc-race-4h-20261201-1000-v2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Second entry for the [make.fun bounty **btc-race-4h-20261201-1000**](https://make.fun/bounty/btc-race-4h-20261201-1000):
race a BTC trading bot live for 4 hours on 1-minute cbBTC/USDC bars, $1,000
paper capital, long only, no short/leverage.

## Strategy — Concept A: micro-ladder on hourly swings

A non-uniform widening dip-ladder under a short rolling anchor. The ladder
separates frequency from direction prediction: price oscillation itself
generates the trades, and the average-entry mechanic means a partial recovery
already sells the stack at a profit.

- **Anchor:** highest close of the last 12 bars (internal warmup 12 bars).
- **Rungs (gaps widen):** anchor −18 bps ($100), −45 bps ($100), −86 bps
  ($150), −149 bps ($150). Max stack $500, one stack at a time, at most one
  rung per bar.
- **Exit:** sell the whole stack at stack VWAP + 31 bps. Time-stop force-exit
  at stack age 67 bars. Hard-cut force-exit below VWAP − 173 bps.
  Stop adding rungs when 4 rungs are filled or the price fell > 71 bps in
  the last 5 bars (freefall).
- **Depth filter:** buy a rung only when the bar's close depth ≥ $580,000
  (cuts ~1 bp of impact per leg). Target exits use the same filter;
  time-stop / hard-cut exits bypass it.
- **Guards G1–G8** (see `main.ts`): no trading during warmup, cash/position
  caps, stack limits, time-stop, depth filter, max slippage 120 bps,
  deterministic (no clock/env/random), unique client ids.
- All prices/thresholds are BigInt arithmetic; no floats touch money.

## QA result — FAILED internal QA (honest record)

Measured on development data only (1440-bar dev kit + 7200-bar external
Coinbase 22–27 Nov 2026; 36 windows of 240 bars). Full detail in
`builder-qa-report.txt`.

- **Full dev window: net PnL −$2.68, 52 trades, max DD 0.57%, fees $2.52 —
  FAILS the dev gate (net PnL > $0), so this bot cannot race.**
- 36 windows: PnL positive 11/36 (median −$0.63); eligible (≥20 trades)
  3/36; trades median 9.5/window.
- Stacks: 130, median gross 28.0 bps but mean 6.46 bps; total stack net
  −$13.93 (63.8% of stacks positive, but losers much bigger than winners).
- Diagnosis: stack cycles are too slow (median 43.5 bars, 41% end in
  time-stop), so frequency fails structurally; payoff asymmetry eats the
  edge. No blind tuning was done on the same data.
- Deterministic: two full dev runs produce byte-identical replies.
- Gemini independent review agrees with the FAIL verdict.

This repository is kept as the frozen build + audit trail. It was NOT
submitted.

## Files

- `main.ts` — the bot (Node 22, `agent-fun/bars-replay/v1`, stdlib only)
- `vendor/makefun-bars.ts` — kit SDK shim, copied byte-for-byte
- `builder-prompt.txt` — the build brief (written before building)
- `builder-qa-report.txt` — full QA report + Gemini review
- `replay_v2.py`, `replay_ext_v2.py`, `analyze_v2.py`, `qa-sweep-v2.json` —
  validated replay drivers + sweep analysis
