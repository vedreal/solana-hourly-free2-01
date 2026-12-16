# Solana Hourly Free II — Volatility-Normalised Momentum Rotation

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/vedreal/solana-hourly-free2-01/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/vedreal/solana-hourly-free2-01/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b)

Python 3.13, standard library only. Entry for the make.fun bounty
"Free Solana Hourly Bars Sprint II: 72h Net PnL (10 Paid Places)"
(harness `bars-replay/v1`, 7 Solana symbols, hourly bars, $10,000 USDC,
25% max weight, 10bp fee + 5bp slippage per side, long only).

## Strategy

- **Score**: weighted log returns over 3/6/12/24h, each divided by realised
  hourly volatility × √horizon (Sharpe-like trend strength), plus a small
  EMA(8)/EMA(21) trend bonus. Volatility normalisation stops the wildest
  memecoin from always winning the ranking on raw return alone.
- **Rotation**: first rebalance after 5 bars of history, then every 6 bars.
  Hold the top 4 scores (25% cap each ⇒ up to fully invested), with hysteresis:
  a held name ranked 5th with an acceptable score is kept, cutting fee churn.
- **Regime**: median score across the universe sets exposure. Broadly negative
  momentum ⇒ top 2 only at 50% exposure (cash beats buy-and-hold in a falling
  tape); neutral ⇒ 95%; positive ⇒ 100%.
- **Risk exits** every bar: 4.5% hard stop, 6.5% trailing stop from the peak
  close since entry; a stopped-out name is benched 12 bars before any rebuy.
- **Scale-in**: fresh positions start at 60% of target and top up at the next
  rebalance only if they still rank. Drift below target is not re-bought.
- **Fee awareness**: no new buys after traded bar 66 of the 72h window (two
  sides of fees for a few hours of exposure is negative expectancy);
  `max_slippage_bps=350` fills normal hourly moves but refuses a >3.5%
  adverse gap at the next open; sell proceeds never fund same-reply buys, so
  rotation buys are deferred one batch and sized on real cash.
- **Guardrails**: a keeper forces a small partial rotation at bars 36/48/60
  if projected trades would miss the 8-trade minimum; drawdown is bounded by
  stops, defensive exposure, and the 25% weight cap.

## Backtest (local simulator, next-open fills, 15bp/side all-in cost)

Parameters were chosen coarsely across regimes, not fitted to one path:
rolling 72h windows over the kit dev set plus 40 synthetic correlated-asset
72h paths per regime (persistent idiosyncratic trends). Mean net PnL on
$10,000 vs the buy-and-hold baseline:

| Window | This bot | Buy-and-hold |
| --- | ---: | ---: |
| Dev set, rolling 72h (9 windows) | -$188 | -$279 |
| Synthetic uptrend | +$1,154 | +$1,414 |
| Synthetic downtrend | -$553 | -$1,267 |
| Synthetic chop | +$170 | +$92 |
| Synthetic up-then-reverse | +$223 | +$101 |
| Synthetic down-then-bounce | +$328 | +$88 |

Dev-window max drawdown across rolling windows: 8.2% (guardrail is 25%);
mean trades per 72h dev window ≈ 37 (guardrail minimum is 8). The bot
deliberately lags buy-and-hold in a straight-line melt-up (it waits 5 bars
for signal and holds 4 names, not 7) in exchange for much smaller losses in
downtrends and positive expectancy in chop/reversal regimes, which is where
beating the baseline is decided. Past/simulated performance does not
guarantee the forward window.

## Layout

- `main.py` — the bot (deterministic, no clock/network/randomness).
- `vendor/makefun_bars.py` — the kit's Python shim for `agent-fun/bars-replay/v1`.
