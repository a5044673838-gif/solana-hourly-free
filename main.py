"""Risk-adjusted momentum rotation for the Solana hourly bars sprint.

Universe: SOL, WETH, JITOSOL, RAY, WIF, POPCAT, FARTCOIN on 1h bars over a
72-hour scored window (paper trading only; nothing is bought for real).

Idea, in one paragraph: every six bars, rank the seven assets by a
volatility-adjusted blend of their 6h / 12h / 24h returns, keep only the
ones in an uptrend (close above EMA24 and positive blended momentum), and
hold the best four of those at roughly equal weight, each capped at 24% of
equity so a cash buffer always remains. Between rebalances a hard -8%
stop-loss (against cost, fees included) and a trend-break exit can fire on
any bar. If nothing is in an uptrend the bot still holds a reduced-size
basket of the three least-bad names, so it keeps some upside exposure and
keeps trading instead of sitting in cash for three days.

Mechanics that matter under this harness:
  * Orders decided on bar k fill at bar k+1's open, so all signals use
    closes only and every order carries max_slippage_bps=100.
  * A sell's proceeds never fund a buy in the same reply, so buys are sized
    from cash already on hand, minus a 2% buffer against rounding/fees.
  * Warm-up batches only build indicator history; no orders are sent then.
  * Amounts are integer quote units (USDC, 6 decimals); orders below the
    minimum notional from hello are skipped.
  * Fully deterministic: no clock, no environment, no randomness. Float
    math is plain + - * / and sqrt on the same inputs every run.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -------------------------------------------------------
TOP_N = 4                # most names held at once (fewer than half the universe rotates)
FALLBACK_N = 3           # names held when nothing is in an uptrend
REBALANCE_EVERY = 6      # bars between rebalances (6h): fee-aware, still ~12 chances in 72h
MAX_WEIGHT = 0.24        # per-name cap, under the 25% harness cap
CASH_BUFFER = 0.02       # fraction of cash never spent, guards insufficient_cash
STOP_LOSS = -0.08        # sell a position worth 8% less than its cost
TREND_BREAK_12H = -0.05  # with price under EMA24, a -5% 12h slide also exits
TRAIL_DRAWDOWN = 0.06    # profitable position 6% under its peak close: lock it in
TRIM_RATIO = 1.25        # rebalance trims a position 25% over its target weight
MIN_HISTORY = 13         # closes needed before the first entry (12h return + 1)
MAX_SLIPPAGE_BPS = 100

# Per-symbol close history (floats; only ratios are used, so scale is free)
# and the peak close seen while a position is open (for the trailing exit).
closes = {}
peak_close = {}
# Target weights from the most recent rebalance and its seq, so the next bar
# can top up buys that the same-reply cash rule starved (sell proceeds land
# one bar after the sells that freed them).
last_want = {}
last_rebalance_seq = -10 ** 9


def ema(values, span):
    """Exponential moving average seeded with the mean of the first `span` values."""
    if len(values) < span:
        span = len(values)
    if span == 0:
        return None
    avg = sum(values[:span]) / span
    k = 2.0 / (span + 1)
    for v in values[span:]:
        avg += k * (v - avg)
    return avg


def ret(values, bars):
    """Return over the last `bars` bars, or None without enough history."""
    if len(values) <= bars or values[-1 - bars] <= 0:
        return None
    return values[-1] / values[-1 - bars] - 1.0


def volatility(values, bars=24):
    """Std-dev of hourly log returns over the last `bars` bars (floor avoids /0)."""
    window = values[-(bars + 1):]
    if len(window) < 4:
        return 0.01
    logs = [math.log(window[i] / window[i - 1]) for i in range(1, len(window)) if window[i - 1] > 0]
    if len(logs) < 3:
        return 0.01
    mean = sum(logs) / len(logs)
    var = sum((x - mean) ** 2 for x in logs) / len(logs)
    return max(math.sqrt(var), 0.001)


def score(values):
    """Risk-adjusted blended momentum; None when history is too short.

    12h return carries the most weight (the window is only 72h), 6h adds
    responsiveness, 24h keeps one hot hour from dominating. Dividing by
    hourly volatility scaled to the horizon stops the wildest memecoin from
    winning the ranking on noise alone.
    """
    r6, r12, r24 = ret(values, 6), ret(values, 12), ret(values, 24)
    if r12 is None:
        return None
    blend = 0.50 * r12
    weight = 0.50
    if r6 is not None:
        blend += 0.30 * r6
        weight += 0.30
    if r24 is not None:
        blend += 0.20 * r24
        weight += 0.20
    blend /= weight
    return blend / (volatility(values) * math.sqrt(12.0)), blend


def ranked(state):
    """[(symbol, score, blend, in_uptrend)] best first, for symbols with history."""
    out = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        values = closes.get(symbol, [])
        if len(values) < MIN_HISTORY or state.close(symbol) is None:
            continue
        scored = score(values)
        if scored is None:
            continue
        value, blend = scored
        trend = ema(values, 24)
        uptrend = trend is not None and values[-1] > trend and blend > 0
        out.append((symbol, value, blend, uptrend))
    # Score descending; symbol name breaks ties so the order is deterministic.
    out.sort(key=lambda row: (-row[1], row[0]))
    return out


def targets(state):
    """(symbol -> target weight) for this rebalance.

    Full size only when at least TOP_N names are in an uptrend; exposure
    scales down with breadth, and with no uptrend at all a half-size basket
    of the least-bad names keeps the bot in the game.
    """
    rows = ranked(state)
    if not rows:
        return {}
    up = [row for row in rows if row[3]]
    if up:
        chosen = up[:TOP_N]
        # Breadth scaling: 1 uptrend name -> 55% invested, 4+ -> ~96%.
        invested = min(0.96, 0.40 + 0.14 * len(up))
    else:
        chosen = rows[:FALLBACK_N]
        invested = 0.45
    per_name = min(MAX_WEIGHT, invested / len(chosen))
    return {row[0]: per_name for row in chosen}


def sell_order(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": int(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}


def buy_order(symbol, amount):
    return {"side": "buy", "symbol": symbol, "notional_quote_units": int(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def exits(state):
    """Symbols to sell right now regardless of the rebalance clock."""
    out = []
    for symbol, held in sorted(state.positions.items()):
        if held.qty <= 0 or held.cost <= 0:
            continue
        value = state.value(symbol, held.qty)
        if value <= held.cost * (1.0 + STOP_LOSS):
            out.append(symbol)
            continue
        # Trailing exit: still in profit but well off the peak close seen
        # while held -- in a 72h window, banking a fading winner beats
        # riding it back to breakeven.
        values_now = closes.get(symbol, [])
        peak = peak_close.get(symbol)
        if (values_now and peak and value > held.cost
                and values_now[-1] <= peak * (1.0 - TRAIL_DRAWDOWN)):
            out.append(symbol)
            continue
        values = closes.get(symbol, [])
        r12 = ret(values, 12)
        trend = ema(values, 24) if values else None
        if r12 is not None and trend is not None and values[-1] < trend and r12 <= TREND_BREAK_12H:
            out.append(symbol)
    return out


def top_up(state, want, min_notional, max_orders):
    """Buy wanted names still materially under target, from landed proceeds."""
    orders = []
    spendable = int(state.cash * (1.0 - CASH_BUFFER))
    for symbol in sorted(want, key=lambda s: -want[s]):
        if len(orders) >= max_orders:
            break
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        goal = int(want[symbol] * state.equity)
        # Only finish a buy that is at least 2% of equity short; smaller
        # gaps are noise and not worth the 15bps round-trip cost.
        if goal - current < max(min_notional, int(0.02 * state.equity)):
            continue
        amount = min(goal - current, spendable, state.weight_room(symbol))
        if amount < min_notional:
            continue
        orders.append(buy_order(symbol, amount))
        spendable -= amount
    return orders


def on_batch(state, batch):
    global last_rebalance_seq
    # 1) Record this batch's closes first: warm-up bars build history too.
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
    for symbol in list(peak_close):
        if symbol not in state.positions:
            del peak_close[symbol]
    for symbol in state.positions:
        values = closes.get(symbol)
        if values:
            peak_close[symbol] = max(peak_close.get(symbol, values[-1]), values[-1])

    if state.warming_up:
        return []

    caps = state.hello["caps"]
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    max_orders = int(caps["max_orders_per_bar"])
    orders = []

    # 2) Risk exits fire on any bar, rebalance or not.
    exiting = exits(state)
    for symbol in exiting:
        orders.append(sell_order(symbol, state.positions[symbol].qty))
    if orders:
        return orders[:max_orders]

    # 3) Top-up bar: the bar right after a rebalance, sell proceeds have
    #    landed, so finish any target buys that cash starved yesterday.
    if state.seq == last_rebalance_seq + 1 and last_want:
        return top_up(state, last_want, min_notional, max_orders)

    # 4) Rebalance every REBALANCE_EVERY tradable bars, anchored so the
    #    first tradable bar is always a rebalance bar.
    tradable_seq = state.seq - state.warmup_bars
    if tradable_seq % REBALANCE_EVERY != 0:
        return []
    if not any(len(v) >= MIN_HISTORY for v in closes.values()):
        return []

    want = targets(state)
    if not want:
        return []
    last_want.clear()
    last_want.update(want)
    last_rebalance_seq = state.seq

    # 5) Sell whatever is held but no longer wanted (whole position), and
    #    trim positions that drifted far over target back toward it.
    for symbol, held in sorted(state.positions.items()):
        if held.qty <= 0:
            continue
        if symbol not in want:
            orders.append(sell_order(symbol, held.qty))
        else:
            current = state.value(symbol, held.qty)
            goal = int(want[symbol] * state.equity)
            if goal > 0 and current > goal * TRIM_RATIO and current - goal >= min_notional:
                trim_qty = held.qty * (current - goal) // current
                if trim_qty > 0:
                    orders.append(sell_order(symbol, trim_qty))

    # 6) Buy wanted names up to their target weight, from cash on hand only
    #    (this reply's sell proceeds land next bar), keeping a buffer and
    #    respecting the harness weight cap via state.weight_room().
    spendable = int(state.cash * (1.0 - CASH_BUFFER))
    held_count = len([s for s in state.positions if s in want])
    for symbol in sorted(want, key=lambda s: -want[s]):
        if len(orders) >= max_orders:
            break
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        goal = int(want[symbol] * state.equity)
        amount = goal - current
        if held is None and held_count >= int(caps["max_open_positions"]):
            continue
        amount = min(amount, spendable, state.weight_room(symbol))
        if amount < min_notional:
            continue
        orders.append(buy_order(symbol, amount))
        spendable -= amount
        if held is None:
            held_count += 1
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
