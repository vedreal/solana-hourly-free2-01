"""Solana hourly bars bot: volatility-normalised multi-horizon momentum rotation.

Strategy (long only, no leverage, stdlib only, deterministic):
  * Score every symbol by weighted log returns over 3/6/12/24h, each divided by
    realised hourly volatility x sqrt(horizon) (a Sharpe-like trend strength),
    plus a small EMA(8)/EMA(21) trend bonus. Vol-normalising stops the wildest
    memecoin from always winning the ranking on raw return alone.
  * Every 6 bars hold the top 4 scores (25% weight cap => up to fully invested),
    with hysteresis: a held name ranked 5th with a still-acceptable score is kept,
    which cuts fee-paying churn (10bp fee + 5bp slippage per side).
  * Market regime from the median score: broadly negative momentum cuts exposure
    to the top 2 at reduced size (cash beats buy-and-hold in a falling tape);
    neutral is near-full, positive is full.
  * Risk exits checked every bar: hard stop and trailing stop from the peak
    close since entry. A name stopped out is benched for 12 bars so the bot does
    not immediately rebuy the falling knife at the next rebalance.
  * Scale-in: a fresh position is bought at 60% of target, topped up at the next
    rebalance only if it still ranks. This also helps clear the 8-trade guardrail.
  * Guardrail keeper: if projected trades (filled-estimate + eventual flatten)
    would fall short of 9 by bar 36/48/60, a small partial rotation is forced.
  * No new buys after traded bar 66 of the 72h window: a position opened that
    late pays two sides of fees for a few hours of exposure.
  * Sell proceeds never fund same-reply buys in this harness, so when a rebalance
    sells anything, the buys are deferred one batch and sized on real cash.
  * max_slippage_bps=350 on every order: wide enough that normal hourly moves
    fill, tight enough to refuse a >3.5% adverse gap at the next open.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HORIZONS = ((3, 1.0), (6, 1.5), (12, 2.0), (24, 1.5))
EMA_WEIGHT = 0.5
WARM_BARS = 5            # first rebalance once 5 closes of history exist (earlier = noise)
REBALANCE_EVERY = 6
TOP_N = 4
TOP_N_DEFENSIVE = 2
REGIME_LO = -0.30        # median score below: defensive
REGIME_HI = 0.30         # median score above: full exposure
EXPOSURE_DEFENSIVE = 0.50
EXPOSURE_NEUTRAL = 0.95
ENTRY_MIN = -0.60        # weakest score still worth buying
EXIT_MIN = -0.80         # hysteresis keep threshold
HYSTERESIS_RANKS = 1
STOP_LOSS = 0.045
TRAILING_STOP = 0.065
BENCH_BARS = 12          # no rebuy after a stop-out
SCALE_IN_FIRST = 0.60
ADD_FRACTION = 0.60      # top up when current value < 60% of target... see below
LAST_BUY_BAR = 66
MAX_SLIPPAGE_BPS = 350
MIN_ORDER_USDC = 50

history = {}             # symbol -> [close as float, ...] in arrival order
entry_close = {}         # symbol -> approx entry close (decision close)
peak_close = {}          # symbol -> highest close since entry
benched_until = {}       # symbol -> traded-seq before which it cannot be bought
next_rebalance = WARM_BARS
pending_buys = None      # (want list, exposure) deferred until sell proceeds land
orders_sent = 0          # estimate of filled trades for the guardrail keeper
guardrail_pending_buy = None
scale_in_pending = set()  # symbols bought at 60% that still owe a top-up


def ema(values, span):
    alpha = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1 - alpha) * out
    return out


def score(closes):
    if len(closes) < 3 or closes[-1] <= 0:
        return None
    window = closes[-25:]
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0]
    vol = statistics.pstdev(rets) if len(rets) > 2 else 0.01
    vol = max(vol, 0.002)
    total = 0.0
    weight_sum = 0.0
    for horizon, weight in HORIZONS:
        if len(closes) > horizon and closes[-1 - horizon] > 0:
            total += weight * math.log(closes[-1] / closes[-1 - horizon]) / (vol * math.sqrt(horizon))
            weight_sum += weight
    if weight_sum == 0:
        return None
    if len(closes) >= 8:
        tail = closes[-21:]
        total += EMA_WEIGHT * (ema(tail, 8) / ema(tail, 21) - 1.0) / vol / 10.0
    return total / weight_sum


def buy_orders(state, want, exposure, traded_seq):
    """Size buys toward exposure/len(want) each, capped by weight room and cash."""
    global orders_sent
    if not want or traded_seq > LAST_BUY_BAR:
        return []
    quote_scale = state.hello["capital"]["quote_scale"]
    unit = 10 ** quote_scale
    equity = state.equity
    target_each = int(equity * exposure / len(want))
    cash = state.cash
    orders = []
    for symbol in want:
        if traded_seq < benched_until.get(symbol, -1):
            continue
        held = state.positions.get(symbol)
        current_value = state.value(symbol, held.qty) if held else 0
        if current_value >= target_each * 0.92:
            scale_in_pending.discard(symbol)
            continue  # already at (near) target; do not churn small top-ups
        if current_value == 0:
            goal = int(target_each * SCALE_IN_FIRST)
        elif symbol in scale_in_pending or current_value < target_each * ADD_FRACTION:
            goal = target_each
        else:
            continue  # drifted below target but not a scale-in remainder: leave it
        amount = min(goal - current_value, state.weight_room(symbol), cash)
        # Leave a small buffer so rounding/fees never push a buy over cash.
        amount = int(amount * 0.995)
        if amount < max(MIN_ORDER_USDC * unit, int(state.hello["fees"]["min_notional_quote_units"])):
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if current_value == 0:
            scale_in_pending.add(symbol)
        else:
            scale_in_pending.discard(symbol)
        cash -= amount
        closes = history.get(symbol)
        if closes:
            if symbol not in entry_close:
                entry_close[symbol] = closes[-1]
                peak_close[symbol] = closes[-1]
    orders_sent += len(orders)
    return orders


def on_batch(state, batch):
    global next_rebalance, pending_buys, orders_sent, guardrail_pending_buy
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    scales = {s["symbol"]: s["price_scale"] for s in state.hello["symbols"]}
    for bar in batch["bars"]:
        sym = bar["symbol"]
        history.setdefault(sym, []).append(int(bar["c"]) / 10 ** scales[sym])
    traded_seq = state.seq - state.warmup_bars
    if state.warming_up:
        return []

    # Forget entry/peak bookkeeping for positions that are gone.
    for sym in list(entry_close):
        if sym not in state.positions:
            entry_close.pop(sym, None)
            peak_close.pop(sym, None)
            scale_in_pending.discard(sym)

    # Deferred buys from a rebalance whose sells have now filled.
    if pending_buys is not None:
        want, exposure = pending_buys
        pending_buys = None
        return buy_orders(state, want, exposure, traded_seq)
    if guardrail_pending_buy is not None:
        symbol = guardrail_pending_buy
        guardrail_pending_buy = None
        return buy_orders(state, [symbol], 0.08, traded_seq)

    scores = {s: score(history.get(s, [])) for s in symbols}
    ranked = sorted((s for s in symbols if scores[s] is not None),
                    key=lambda s: (-scores[s], s))

    # Risk exits, checked every bar.
    sells = []
    for sym, held in list(state.positions.items()):
        closes = history.get(sym)
        if not closes or sym not in entry_close:
            continue
        close = closes[-1]
        peak_close[sym] = max(peak_close.get(sym, close), close)
        if close < entry_close[sym] * (1 - STOP_LOSS) or close < peak_close[sym] * (1 - TRAILING_STOP):
            sells.append({"side": "sell", "symbol": sym, "qty": held.qty,
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
            benched_until[sym] = traded_seq + BENCH_BARS
    if sells:
        orders_sent += len(sells)
        return sells

    # Guardrail keeper: projected trades = sent + flatten of current holdings.
    projected = orders_sent + len(state.positions)
    if traded_seq in (36, 48, 60) and projected < 9 and state.positions and ranked:
        # Sell a quarter of the largest holding; buy the best non-held next bar.
        largest = max(state.positions,
                      key=lambda s: state.value(s, state.positions[s].qty))
        qty = state.positions[largest].qty // 4
        candidates = [s for s in ranked if s not in state.positions]
        if qty > 0 and candidates:
            guardrail_pending_buy = candidates[0]
            orders_sent += 1
            return [{"side": "sell", "symbol": largest, "qty": qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    if traded_seq < next_rebalance or not ranked:
        return []
    next_rebalance = traded_seq + REBALANCE_EVERY

    median_score = statistics.median([scores[s] for s in ranked])
    if median_score < REGIME_LO:
        exposure, top_n = EXPOSURE_DEFENSIVE, TOP_N_DEFENSIVE
    elif median_score > REGIME_HI:
        exposure, top_n = 1.0, TOP_N
    else:
        exposure, top_n = EXPOSURE_NEUTRAL, TOP_N

    want = [s for s in ranked[:top_n] if scores[s] > ENTRY_MIN]
    for sym in list(state.positions):
        if (sym not in want and sym in ranked[:top_n + HYSTERESIS_RANKS]
                and scores.get(sym) is not None and scores[sym] > EXIT_MIN):
            want.append(sym)

    rotation_sells = [
        {"side": "sell", "symbol": sym, "qty": held.qty,
         "max_slippage_bps": MAX_SLIPPAGE_BPS}
        for sym, held in state.positions.items() if sym not in want
    ]
    if rotation_sells:
        pending_buys = (want, exposure)
        orders_sent += len(rotation_sells)
        return rotation_sells
    return buy_orders(state, want, exposure, traded_seq)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
