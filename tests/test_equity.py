"""Daily equity snapshots (M2) and spec 9 item 5: equity at any date is
recomputable from the log alone and matches the stored snapshot."""

from decimal import Decimal as D

from conftest import sig

from trading_lab import storage
from trading_lab.engine import equity_from_log, run
from trading_lab.models import Bar
from trading_lab.sources import InMemoryPriceSource, ListSignalSource


def _scenario(day):
    """Three symbols, moving prices, an exit, a re-entry and a gap through a stop."""
    bars = []
    for i, s in enumerate(["SPY", "QQQ", "AAPL"]):
        for n in range(20):
            p = D(100 + i * 10 + n)
            bars.append(Bar(symbol=s, date=day(n), open=p, high=p + 2, low=p - 1, close=p + 1))
    # Replace AAPL day 12 with a gap far below any stop.
    bars = [b for b in bars if not (b.symbol == "AAPL" and b.date == day(12))]
    bars.append(Bar(symbol="AAPL", date=day(12), open=D("80"), high=D("82"), low=D("78"), close=D("81")))
    rows = [sig("SPY", day(0)), sig("QQQ", day(1)), sig("AAPL", day(2)),
            sig("SPY", day(6), "exit_long"), sig("SPY", day(9))]
    return rows, InMemoryPriceSource(bars)


def test_one_snapshot_per_trading_day(day, prices_factory):
    rows, prices = _scenario(day)
    res = run(ListSignalSource(rows).alerts(), prices)
    assert [s.date for s in res.snapshots] == prices.trading_days()
    assert res.snapshots[0].equity == D("10000")  # nothing filled before day 1's open


def test_snapshot_marks_positions_at_close(day):
    rows, prices = _scenario(day)
    res = run(ListSignalSource(rows).alerts(), prices)
    last = res.snapshots[-1]
    expected = sum(p.qty * prices.bar(s, last.date).close for s, p in res.positions.items())
    assert last.positions_value == expected
    assert last.equity == last.cash + last.positions_value == res.cash + expected


def test_equity_recomputed_from_log_matches_every_snapshot(day, tmp_path):
    rows, prices = _scenario(day)
    res = run(ListSignalSource(rows).alerts(), prices)
    assert any(o.origin == "stop" and o.status == "filled" for o in res.orders)  # scenario sanity

    conn = storage.connect(tmp_path / "run.sqlite")
    storage.save_result(conn, res, received_at="t")
    fills = storage.load_fills(conn)
    stored = storage.load_snapshots(conn)
    assert stored == res.snapshots
    for snap in stored:
        assert equity_from_log(fills, prices, snap.date) == snap
