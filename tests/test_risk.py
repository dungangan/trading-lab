"""Unit tests for every risk rule in spec section 6, including edge cases."""

from decimal import Decimal as D

import pytest

from trading_lab import risk


# --- max position size: 20% of equity -------------------------------------------

def test_position_size_under_limit():
    ok, _ = risk.check_position_size(D("1999.99"), D("10000"), D("0.20"))
    assert ok


def test_position_size_exactly_at_limit_is_allowed():
    ok, _ = risk.check_position_size(D("2000"), D("10000"), D("0.20"))
    assert ok


def test_position_size_over_limit_rejected_with_reason():
    ok, reason = risk.check_position_size(D("2000.01"), D("10000"), D("0.20"))
    assert not ok
    assert "equity" in reason


def test_position_size_zero_equity_rejected():
    ok, _ = risk.check_position_size(D("1"), D("0"), D("0.20"))
    assert not ok


# --- max total exposure: 80% of equity --------------------------------------------

def test_exposure_cap_allows_up_to_limit():
    ok, _ = risk.check_total_exposure(D("6000"), D("2000"), D("10000"), D("0.80"))
    assert ok


def test_exposure_cap_rejects_over_limit():
    ok, reason = risk.check_total_exposure(D("6500"), D("2000"), D("10000"), D("0.80"))
    assert not ok
    assert "exposure" in reason


# --- max open positions: 4 ------------------------------------------------------

@pytest.mark.parametrize("open_count,allowed", [(0, True), (3, True), (4, False), (5, False)])
def test_max_open_positions(open_count, allowed):
    assert risk.check_max_open_positions(open_count, 4)[0] is allowed


# --- max new entries per day: 3 ---------------------------------------------------

@pytest.mark.parametrize("entries,allowed", [(0, True), (2, True), (3, False)])
def test_daily_entries(entries, allowed):
    assert risk.check_daily_entries(entries, 3)[0] is allowed


# --- no negative cash ------------------------------------------------------------

def test_cash_exactly_enough_is_allowed():
    assert risk.check_cash(D("1000"), D("1000"))[0]


def test_insufficient_cash_rejected():
    ok, reason = risk.check_cash(D("999.99"), D("1000"))
    assert not ok
    assert "insufficient cash" in reason


# --- long only -------------------------------------------------------------------

@pytest.mark.parametrize("held,sell,allowed", [(10, 10, True), (10, 5, True), (10, 11, False),
                                               (0, 1, False), (10, 0, False)])
def test_long_only(held, sell, allowed):
    assert risk.check_long_only(held, sell)[0] is allowed


# --- sizing (spec 7) -------------------------------------------------------------

def test_size_floors_to_whole_shares():
    # 20% of 10,000 = 2,000; 2,000 / 333 = 6.006 -> 6
    assert risk.size_position(D("10000"), D("0"), D("333"), D("0.20"), D("0.80")) == 6


def test_size_limited_by_exposure_room():
    # 80% of 10,000 = 8,000, already 7,000 exposed -> room 1,000 < 2,000; 1,000/100 = 10
    assert risk.size_position(D("10000"), D("7000"), D("100"), D("0.20"), D("0.80")) == 10


def test_size_zero_when_exposure_full():
    assert risk.size_position(D("10000"), D("8000"), D("100"), D("0.20"), D("0.80")) == 0


def test_size_zero_when_price_above_budget():
    assert risk.size_position(D("10000"), D("0"), D("2500"), D("0.20"), D("0.80")) == 0


def test_affordable_qty_accounts_for_commission():
    # 1000 / (100 * 1.0005) = 9.995 -> 9, not 10
    assert risk.max_affordable_qty(D("1000"), D("100"), D("0.0005")) == 9


# --- protective stop (8% below fill) -------------------------------------------------

def test_protective_stop_is_8pct_below_fill():
    assert risk.protective_stop_price(D("100"), D("0.08")) == D("92.00")


@pytest.mark.parametrize("fill,stop", [
    ("110.055", "101.25"),  # 101.2506 -> 101.25
    ("100.05", "92.04"),    # 92.046 -> 92.04: rounded DOWN, not to nearest
    ("135.4429", "124.60"), # 124.6074... (the real NVDA fill from the M2 demo)
])
def test_protective_stop_rounds_down_to_cent(fill, stop):
    assert risk.protective_stop_price(D(fill), D("0.08")) == D(stop)


def test_stop_not_triggered_when_low_above_stop():
    assert risk.stop_fill_price(bar_open=D("100"), bar_low=D("92.01"), stop=D("92")) is None


def test_stop_triggered_intraday_fills_at_stop():
    # Opens above the stop, trades down through it: the stop order fills at the stop.
    assert risk.stop_fill_price(bar_open=D("100"), bar_low=D("90"), stop=D("92")) == D("92")


def test_stop_low_exactly_at_stop_triggers():
    assert risk.stop_fill_price(bar_open=D("100"), bar_low=D("92"), stop=D("92")) == D("92")


def test_gap_down_through_stop_fills_at_open_not_at_stop():
    """The classic bug: price gaps below the stop overnight.

    Previous close was above 92, stop sits at 92, the next bar OPENS at 85. No
    trade ever printed at 92 that day, so a fill at 92 is fiction (and flatters
    results). The stop becomes a market order at the open: fill at 85.
    """
    fill = risk.stop_fill_price(bar_open=D("85"), bar_low=D("83"), stop=D("92"))
    assert fill == D("85")
    assert fill != D("92")
    assert fill < D("92")  # gap fills are always worse than the stop


def test_gap_down_exactly_to_stop_fills_at_open():
    assert risk.stop_fill_price(bar_open=D("92"), bar_low=D("91"), stop=D("92")) == D("92")


def test_gap_fill_is_open_even_if_bar_later_recovers_above_stop():
    # Opens at 88 (below 92), rallies to close at 95: still filled at the 88 open.
    assert risk.stop_fill_price(bar_open=D("88"), bar_low=D("88"), stop=D("92")) == D("88")
