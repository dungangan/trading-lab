from decimal import Decimal as D

from conftest import flat_bars, sig

from trading_lab.engine import ingest, rebuild_from_fills, run
from trading_lab.models import Bar
from trading_lab.sources import ListSignalSource


def alerts(*rows):
    return ListSignalSource(rows).alerts()


# --- fill timing: next trading day's open, never the alert bar's close -------------------

def test_buy_fills_at_next_open_not_alert_close(day, prices_factory):
    bars = [
        Bar(symbol="SPY", date=day(0), open=D("95"), high=D("101"), low=D("94"), close=D("100")),
        Bar(symbol="SPY", date=day(1), open=D("110"), high=D("112"), low=D("108"), close=D("111")),
    ]
    res = run(alerts(sig("SPY", day(0))), prices_factory(bars))

    (fill,) = res.fills
    assert fill.fill_date == day(1)
    assert fill.raw_price == D("110")  # next open, not the 100 close of the alert bar
    assert fill.fill_price == D("110") * D("1.0005")  # + 0.05% slippage
    assert fill.commission == fill.qty * fill.fill_price * D("0.0005")
    # floor(2000 / 110.055) = 18
    assert fill.qty == 18
    assert res.positions["SPY"].stop_price == D("101.25")  # 110.055 * 0.92 = 101.2506, down to the cent


def test_no_next_bar_leaves_order_pending(day, prices_factory):
    res = run(alerts(sig("SPY", day(2))), prices_factory(flat_bars("SPY", 3)))
    assert res.fills == []
    assert [o.status for o in res.orders] == ["pending"]
    assert res.cash == D("10000")


def test_exit_sells_full_position_at_next_open(day, prices_factory):
    res = run(alerts(sig("SPY", day(0)), sig("SPY", day(3), "exit_long")),
              prices_factory(flat_bars("SPY", 6)))
    buy, sell = res.fills
    assert sell.side == "SELL" and sell.qty == buy.qty and sell.fill_date == day(4)
    assert sell.fill_price == D("100") * D("0.9995")
    assert res.positions == {}
    # Flat prices: we lose exactly costs on both sides.
    costs = buy.commission + sell.commission + buy.slippage + sell.slippage
    assert res.cash == D("10000") - costs


# --- decision logic (spec 5) -----------------------------------------------------

def test_entry_ignored_when_position_open(day, prices_factory):
    res = run(alerts(sig("SPY", day(0)), sig("SPY", day(2))), prices_factory(flat_bars("SPY", 5)))
    assert [d.proposed_action for d in res.decisions] == ["BUY", "NONE"]
    assert "already open" in res.decisions[1].reason
    assert len(res.fills) == 1


def test_exit_ignored_without_position(day, prices_factory):
    res = run(alerts(sig("SPY", day(0), "exit_long")), prices_factory(flat_bars("SPY", 3)))
    (d,) = res.decisions
    assert d.proposed_action == "NONE" and not d.accepted
    assert res.orders == []


def test_max_new_entries_per_day(day, prices_factory):
    syms = ["SPY", "QQQ", "AAPL", "MSFT"]
    res = run(alerts(*[sig(s, day(0)) for s in syms]),
              prices_factory(*[flat_bars(s, 3) for s in syms]))
    assert [d.accepted for d in res.decisions] == [True, True, True, False]
    assert "daily_entries" in res.decisions[3].reason
    assert len(res.fills) == 3


def test_max_open_positions(day, prices_factory):
    syms = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]
    res = run(alerts(*[sig(s, day(i)) for i, s in enumerate(syms)]),
              prices_factory(*[flat_bars(s, 8) for s in syms]))
    assert [d.accepted for d in res.decisions] == [True, True, True, True, False]
    assert "max_open_positions" in res.decisions[4].reason
    assert len(res.positions) == 4


def test_exposure_cap_holds_after_four_full_positions(day, prices_factory):
    syms = ["SPY", "QQQ", "AAPL", "MSFT"]
    res = run(alerts(*[sig(s, day(i)) for i, s in enumerate(syms)]),
              prices_factory(*[flat_bars(s, 8) for s in syms]))
    exposure = sum(p.qty * D("100") for p in res.positions.values())
    equity = res.cash + exposure
    assert exposure <= equity * D("0.80")
    assert res.cash > 0


def test_price_too_high_for_budget_rejects_order_with_reason(day, prices_factory):
    res = run(alerts(sig("NVDA", day(0), close="5000")),
              prices_factory(flat_bars("NVDA", 3, price="5000")))
    (o,) = res.orders
    assert o.status == "rejected" and "0 shares" in o.reject_reason
    assert res.cash == D("10000")


# --- alert validation and idempotency --------------------------------------------

def test_duplicate_alert_ignored(day):
    recs = ingest(alerts(sig("SPY", day(0)), sig("SPY", day(0))))
    assert [r.status for r in recs] == ["accepted", "duplicate"]


def test_same_bar_different_signal_is_not_duplicate(day):
    recs = ingest(alerts(sig("SPY", day(0)), sig("SPY", day(0), "exit_long")))
    assert [r.status for r in recs] == ["accepted", "accepted"]


def test_malformed_alerts_rejected_and_kept(day):
    rows = [
        sig("SPY", day(0), signal="buy_now"),     # not an allowed signal
        sig("SPY", day(0), close="-1"),           # non-positive price
        sig("SPY", day(0), timeframe="60"),       # intraday
        sig("SPY", day(0), surprise="x"),         # unknown field
        {"symbol": "SPY"},                        # missing fields
    ]
    recs = ingest(alerts(*rows))
    assert all(r.status == "rejected" and r.reject_reason for r in recs)
    assert all(r.raw_payload for r in recs)  # raw payload stored even when rejected


def test_tradingview_style_bar_time_parsed(day):
    (r,) = ingest(alerts(sig("SPY", day(0), bar_time="2026-01-05T00:00:00Z")))
    assert r.status == "accepted" and r.signal.bar_time == day(0)


# --- determinism and replay ----------------------------------------------------------

def _scenario(day, prices_factory):
    syms = ["SPY", "QQQ", "AAPL"]
    bars = []
    for i, s in enumerate(syms):
        bars += [Bar(symbol=s, date=day(n), open=D(100 + n + i), high=D(102 + n + i),
                     low=D(99 + n + i), close=D(101 + n + i)) for n in range(15)]
    rows = [sig("SPY", day(0)), sig("QQQ", day(1)), sig("SPY", day(5), "exit_long"),
            sig("AAPL", day(6)), sig("SPY", day(8)), sig("QQQ", day(10), "exit_long")]
    return rows, prices_factory(bars)


def test_same_inputs_same_portfolio(day, prices_factory):
    rows, prices = _scenario(day, prices_factory)
    a = run(alerts(*rows), prices)
    b = run(alerts(*rows), prices)
    assert a == b


def test_fill_log_alone_reproduces_state(day, prices_factory):
    rows, prices = _scenario(day, prices_factory)
    res = run(alerts(*rows), prices)
    cash, positions = rebuild_from_fills(res.fills)
    assert cash == res.cash
    assert positions == res.positions
