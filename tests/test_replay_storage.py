import csv
import json
import sqlite3

import pytest
from conftest import flat_bars

from trading_lab import storage
from trading_lab.__main__ import main
from trading_lab.engine import rebuild_from_fills, run
from trading_lab.sources import CsvPriceSource, CsvSignalSource


@pytest.fixture
def files(tmp_path, day):
    prices = tmp_path / "prices.csv"
    with prices.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "date", "open", "high", "low", "close"])
        for s in ("SPY", "QQQ"):
            for b in flat_bars(s, 10):
                w.writerow([b.symbol, b.date.isoformat(), b.open, b.high, b.low, b.close])

    signals = tmp_path / "signals.csv"
    with signals.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "timeframe", "bar_time", "close", "signal", "rule", "indicators"])
        w.writerow(["SPY", "1D", day(0).isoformat(), "100", "entry_long", "r",
                    json.dumps({"sma50": 99.5, "sma200": 95})])
        w.writerow(["SPY", "1D", day(0).isoformat(), "100", "entry_long", "r", ""])  # duplicate
        w.writerow(["QQQ", "1D", day(1).isoformat(), "100", "entry_long", "r", ""])
        w.writerow(["QQQ", "1D", day(2).isoformat(), "abc", "entry_long", "r", ""])  # malformed
        w.writerow(["QQQ", "1D", day(4).isoformat(), "100", "exit_long", "r", ""])
        w.writerow(["SPY", "1D", day(3).isoformat(), "100", "entry_long", "r", "{not json"])
    return signals, prices


def test_csv_replay_is_deterministic_and_db_matches_log(files, tmp_path):
    signals, prices = files
    r1 = run(CsvSignalSource(signals).alerts(), CsvPriceSource(prices))
    r2 = run(CsvSignalSource(signals).alerts(), CsvPriceSource(prices))
    assert r1 == r2
    assert [a.status for a in r1.alerts] == [
        "accepted", "duplicate", "accepted", "rejected", "accepted", "rejected"]

    conn = storage.connect(tmp_path / "run.sqlite")
    storage.save_result(conn, r1, received_at="2026-01-01T00:00:00+00:00")

    fills = storage.load_fills(conn)
    assert fills == r1.fills  # Decimal TEXT round-trip is exact
    cash, positions = rebuild_from_fills(fills)
    assert cash == r1.cash
    assert positions == r1.positions == storage.load_positions(conn)
    assert list(positions) == ["SPY"]


def test_db_refuses_second_run(files, tmp_path):
    signals, prices = files
    res = run(CsvSignalSource(signals).alerts(), CsvPriceSource(prices))
    conn = storage.connect(tmp_path / "run.sqlite")
    storage.save_result(conn, res, received_at="t")
    with pytest.raises(RuntimeError):
        storage.save_result(conn, res, received_at="t")


def test_cli_replay(files, tmp_path, capsys):
    signals, prices = files
    db = tmp_path / "cli.sqlite"
    assert main(["replay", "--signals", str(signals), "--prices", str(prices), "--db", str(db)]) == 0
    assert "fills: 3" in capsys.readouterr().out
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 3
