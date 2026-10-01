"""Risk rules (spec section 6).

Every rule is a small pure function. Checks return `(allowed, reason)`.
No I/O, no state, no clocks: the engine passes everything in.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

RiskResult = tuple[bool, str]

ZERO = Decimal("0")


def check_position_size(order_value: Decimal, equity: Decimal, max_pct: Decimal) -> RiskResult:
    """A single position may not exceed `max_pct` of current equity."""
    if equity <= 0:
        return False, f"equity {equity} <= 0"
    limit = equity * max_pct
    if order_value > limit:
        return False, f"position {order_value} > {max_pct:%} of equity ({limit})"
    return True, f"position {order_value} <= {max_pct:%} of equity ({limit})"


def check_total_exposure(
    current_exposure: Decimal, order_value: Decimal, equity: Decimal, max_pct: Decimal
) -> RiskResult:
    """Total market value of open positions after the order may not exceed `max_pct` of equity."""
    if equity <= 0:
        return False, f"equity {equity} <= 0"
    limit = equity * max_pct
    after = current_exposure + order_value
    if after > limit:
        return False, f"exposure after order {after} > {max_pct:%} of equity ({limit})"
    return True, f"exposure after order {after} <= {max_pct:%} of equity ({limit})"


def check_max_open_positions(open_positions: int, max_positions: int) -> RiskResult:
    """`open_positions` must already include pending (not yet filled) entries."""
    if open_positions >= max_positions:
        return False, f"open positions {open_positions} >= max {max_positions}"
    return True, f"open positions {open_positions} < max {max_positions}"


def check_daily_entries(entries_today: int, max_entries: int) -> RiskResult:
    if entries_today >= max_entries:
        return False, f"new entries today {entries_today} >= max {max_entries}"
    return True, f"new entries today {entries_today} < max {max_entries}"


def check_cash(cash: Decimal, cost: Decimal) -> RiskResult:
    """No negative cash, no leverage: the full cost (incl. commission) must be covered."""
    if cost > cash:
        return False, f"insufficient cash: cost {cost} > cash {cash}"
    return True, f"cash {cash} covers cost {cost}"


def check_long_only(held_qty: int, sell_qty: int) -> RiskResult:
    """A SELL may never take a position below zero (no shorting)."""
    if sell_qty <= 0:
        return False, f"sell qty {sell_qty} must be positive"
    if sell_qty > held_qty:
        return False, f"sell qty {sell_qty} > held {held_qty} (would be short)"
    return True, f"sell qty {sell_qty} <= held {held_qty}"


def size_position(
    equity: Decimal,
    current_exposure: Decimal,
    price: Decimal,
    max_position_pct: Decimal,
    max_exposure_pct: Decimal,
) -> int:
    """Spec 7: floor(min(max_pos% of equity, available exposure room) / price) whole shares."""
    if price <= 0 or equity <= 0:
        return 0
    room = max(ZERO, equity * max_exposure_pct - current_exposure)
    budget = min(equity * max_position_pct, room)
    return int((budget / price).to_integral_value(rounding=ROUND_FLOOR))


def max_affordable_qty(cash: Decimal, price: Decimal, commission_rate: Decimal) -> int:
    """Largest whole qty whose cost incl. commission fits in cash."""
    if price <= 0 or cash <= 0:
        return 0
    return int((cash / (price * (1 + commission_rate))).to_integral_value(rounding=ROUND_FLOOR))


CENT = Decimal("0.01")


def protective_stop_price(fill_price: Decimal, stop_pct: Decimal, tick: Decimal = CENT) -> Decimal:
    """Stop sits `stop_pct` below the (effective) entry fill price, on the tick grid.

    Real stop orders are placed on the price tick (one cent for US stocks).
    Rounding DOWN keeps the stop at least `stop_pct` away, never tighter.
    """
    return (fill_price * (1 - stop_pct)).quantize(tick, rounding=ROUND_FLOOR)


def atr_stop_price(fill_price: Decimal, atr: Decimal, multiple: Decimal,
                   tick: Decimal = CENT) -> Decimal:
    """Volatility stop: `multiple` ATRs below the fill, rounded down to the tick.

    Never below one tick: an ATR wider than the price would otherwise give a
    zero or negative stop, which is no stop at all.
    """
    return max(tick, (fill_price - multiple * atr).quantize(tick, rounding=ROUND_FLOOR))


def stop_fill_price(bar_open: Decimal, bar_low: Decimal, stop: Decimal) -> Decimal | None:
    """Where a protective stop on a long position fills on this daily bar, or None.

    - Bar opens at or below the stop (gap through it): the stop order becomes a
      market order at the open, so we get the OPEN, which is worse than the stop.
      Filling at the stop here would be a fill at a price that never traded.
    - Bar opens above the stop and trades down to it (low <= stop): fill at the stop.
    - Otherwise: not triggered.

    The returned price is before slippage; the engine applies costs.
    """
    if bar_open <= stop:
        return bar_open
    if bar_low <= stop:
        return stop
    return None
