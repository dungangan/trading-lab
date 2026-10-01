"""Protective stops inside the engine (M2), including the gap-through-stop case.

Setup shared by most tests: entry_long on day 0, BUY fills at day 1's open of
100. Effective fill 100 * 1.0005 = 100.05, stop = 100.05 * 0.92 = 92.046,
rounded down to the cent: 92.04. qty = floor(2000 / 100.05) = 19.
"""

from decimal import Decimal as D

from conftest import sig

from trading_lab.engine import rebuild_from_fills, run
from trading_lab.models import Bar
from trading_lab.sources import InMemoryPriceSource, ListSignalSource

STOP = D("92.04")
SELL_SLIP = D("0.9995")


def bar(d, o, h, low, c, sym="SPY"):
    return Bar(symbol=sym, date=d, open=D(o), high=D(h), low=D(low), close=D(c))


def flat(d, p="100", sym="SPY"):
    return bar(d, p, p, p, p, sym)


def go(rows, bars):
    return run(ListSignalSource(rows).alerts(), InMemoryPriceSource(bars))


def stop_fills(res):
    stop_ids = {o.id for o in res.orders if o.origin == "stop"}
    return [f for f in res.fills if f.order_id in stop_ids]


def test_stop_price_set_from_effective_fill(day):
    res = go([sig("SPY", day(0))], [flat(day(0)), flat(day(1)), flat(day(2))])
    assert res.positions["SPY"].stop_price == STOP
    assert stop_fills(res) == []


def test_engine_gap_down_through_stop_fills_at_open_not_at_stop(day):
    """The core case end to end: the bar opens at 85, below the 92.046 stop."""
    bars = [flat(day(0)), flat(day(1)), flat(day(2)), bar(day(3), "85", "86", "83", "84")]
    res = go([sig("SPY", day(0))], bars)

    (f,) = stop_fills(res)
    assert f.fill_date == day(3)
    assert f.raw_price == D("85")          # the open, NOT the stop
    assert f.raw_price != STOP
    assert f.fill_price == D("85") * SELL_SLIP  # slippage applies to gap fills too
    assert f.qty == 19
    assert res.positions == {}


def test_engine_intraday_stop_fills_at_stop(day):
    bars = [flat(day(0)), flat(day(1)), bar(day(2), "95", "96", "90", "91")]
    res = go([sig("SPY", day(0))], bars)
    (f,) = stop_fills(res)
    assert f.raw_price == STOP
    assert f.fill_price == STOP * SELL_SLIP
    assert f.slippage == f.qty * (STOP - STOP * SELL_SLIP)


def test_no_stop_when_low_stays_above(day):
    bars = [flat(day(0)), flat(day(1)), bar(day(2), "95", "96", "92.05", "93")]
    res = go([sig("SPY", day(0))], bars)
    assert stop_fills(res) == [] and "SPY" in res.positions


def test_stop_checked_on_entry_day(day):
    # Buys at day 1's open of 100, then trades down to 90 the same day.
    bars = [flat(day(0)), bar(day(1), "100", "101", "90", "91"), flat(day(2), "91")]
    res = go([sig("SPY", day(0))], bars)
    buy, stop = res.fills
    assert buy.fill_date == stop.fill_date == day(1)
    assert stop.raw_price == STOP  # entry-day stops can only trigger intraday, never on a gap
    assert res.positions == {}


def test_intraday_stop_then_same_day_exit_signal_is_noop(day):
    bars = [flat(day(0)), flat(day(1)), bar(day(2), "95", "96", "90", "91"), flat(day(3), "91")]
    res = go([sig("SPY", day(0)), sig("SPY", day(2), "exit_long")], bars)
    assert len([f for f in res.fills if f.side == "SELL"]) == 1
    assert len(stop_fills(res)) == 1
    exit_decision = res.decisions[-1]
    assert exit_decision.proposed_action == "NONE" and "no open position" in exit_decision.reason


def test_pending_exit_fills_at_open_before_stop_and_sells_once(day):
    # exit_long on day 2's close; day 3 gaps to 85, below the stop. The pending
    # exit fills at the open; the stop finds nothing left to sell.
    bars = [flat(day(0)), flat(day(1)), flat(day(2)), bar(day(3), "85", "86", "83", "84")]
    res = go([sig("SPY", day(0)), sig("SPY", day(2), "exit_long")], bars)
    sells = [f for f in res.fills if f.side == "SELL"]
    assert len(sells) == 1
    assert stop_fills(res) == []
    assert sells[0].raw_price == D("85") and sells[0].fill_date == day(3)


def test_reentry_allowed_after_stop(day):
    bars = [flat(day(0)), flat(day(1)), bar(day(2), "95", "96", "90", "91"),
            flat(day(3), "91"), flat(day(4), "91"), flat(day(5), "91")]
    res = go([sig("SPY", day(0)), sig("SPY", day(3))], bars)
    assert [f.side for f in res.fills] == ["BUY", "SELL", "BUY"]
    assert res.positions["SPY"].opened_at == day(4)


def test_stop_exits_rebuild_from_log(day):
    bars = [flat(day(0)), flat(day(1)), flat(day(2)), bar(day(3), "85", "86", "83", "84")]
    res = go([sig("SPY", day(0))], bars)
    assert rebuild_from_fills(res.fills) == (res.cash, res.positions)
