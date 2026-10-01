"""ATR stops in the engine, backtest metrics, benchmarks and the daily job (M3)."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pandas as pd
import pytest
from conftest import START, flat_bars, random_bars, sig

from trading_lab import storage
from trading_lab.backtest import format_report, run_backtest
from trading_lab.daily import last_closed_session, run_daily
from trading_lab.engine import equity_from_log, rebuild_from_fills, run
from trading_lab.metrics import buy_and_hold, curve_stats
from trading_lab.models import EngineConfig, RiskConfig
from trading_lab.rules import STRATEGIES
from trading_lab.sources import InMemoryPriceSource, ListSignalSource

ATR_CFG = EngineConfig(risk=RiskConfig(stop_atr_multiple=D("4")))


# --- ATR stop -------------------------------------------------------------------

def test_atr_stop_is_four_atr_below_fill(day):
    res = run(ListSignalSource([sig("SPY", day(0), indicators={"atr10": "2.5"})]).alerts(),
              InMemoryPriceSource(flat_bars("SPY", 3)), ATR_CFG)
    # fill 100 * 1.0005 = 100.05; stop 100.05 - 4 * 2.5 = 90.05
    assert res.positions["SPY"].stop_price == D("90.05")
    assert res.fills[0].stop_price == D("90.05")
    assert rebuild_from_fills(res.fills, ATR_CFG) == (res.cash, res.positions)


def test_atr_stop_without_atr_rejects_the_order(day):
    res = run(ListSignalSource([sig("SPY", day(0))]).alerts(),
              InMemoryPriceSource(flat_bars("SPY", 3)), ATR_CFG)
    (o,) = res.orders
    assert o.status == "rejected" and "atr10" in o.reject_reason
    assert res.cash == D("10000")


def test_stop_tick_is_configurable(day):
    cfg = EngineConfig(risk=RiskConfig(stop_tick=D("0.0001")))
    res = run(ListSignalSource([sig("SPY", day(0))]).alerts(), InMemoryPriceSource(flat_bars("SPY", 3)), cfg)
    assert res.positions["SPY"].stop_price == D("92.0460")  # 100.05 * 0.92, not cut to 92.04


# --- metrics ------------------------------------------------------------------------

def test_curve_stats_drawdown_and_cagr():
    d0 = date(2020, 1, 1)
    days = [d0, d0 + timedelta(days=100), d0 + timedelta(days=200), d0 + timedelta(days=730)]
    s = curve_stats(days, [100.0, 150.0, 90.0, 121.0])
    assert s.max_drawdown == pytest.approx(0.4)  # 150 -> 90
    assert (s.dd_peak, s.dd_trough) == (days[1], days[2])
    assert s.total_return == pytest.approx(0.21)
    assert s.cagr == pytest.approx(1.21 ** (365.25 / 730) - 1)


def test_buy_and_hold_buys_whole_shares_once_and_marks_to_close():
    bars = flat_bars("SPY", 3, price="100")
    days, curve, costs = buy_and_hold(InMemoryPriceSource(bars), ["SPY"], D("10000"))
    # 10000 / (100.05 * 1.0005) = 99.9 -> 99 shares; marked at 100.
    cost = 99 * D("100.05") * D("1.0005")
    assert curve == [float(D("10000") - cost + 99 * 100)] * 3
    assert costs == pytest.approx(float(99 * D("100.05") * D("0.0005") + 99 * D("0.05")))


# --- backtest end to end ---------------------------------------------------------------

def _prices():
    syms = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]
    return InMemoryPriceSource([b for i, s in enumerate(syms) for b in random_bars(s, 1200, seed=100 + i)])


@pytest.mark.parametrize("key", list(STRATEGIES))
def test_backtest_is_deterministic_and_reconciles(key):
    prices = _prices()
    start, end = START + timedelta(days=300), START + timedelta(days=1199)
    a = run_backtest(STRATEGIES[key], prices, start, end)
    b = run_backtest(STRATEGIES[key], prices, start, end)
    assert a.engine == b.engine
    assert a.engine.fills, "scenario must trade"
    assert all(f.fill_date >= start for f in a.engine.fills)
    # Equity on every day is reproducible from the fills alone (spec 9, item 5).
    window = prices.clipped(start, end)
    cfg = STRATEGIES[key].engine_config(D("0.0001"))
    for snap in a.engine.snapshots[::50]:
        assert equity_from_log(a.engine.fills, window, snap.date, cfg) == snap
    assert set(a.benchmarks) == {"buy & hold SPY", "equal-weight buy & hold (5)"}
    assert key in format_report([a])


def test_backtest_signals_use_warmup_but_trade_only_in_window():
    prices = _prices()
    start = START + timedelta(days=300)
    res = run_backtest(STRATEGIES["sma50_200"], prices, start, START + timedelta(days=1199))
    first = min(a.signal.bar_time for a in res.engine.alerts)
    assert first >= start  # SMA200 warmed up on the 300 earlier bars, nothing traded there


# --- daily job -------------------------------------------------------------------------

def _ny(y, m, d, hh, mm):
    from zoneinfo import ZoneInfo
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def test_last_closed_session_never_uses_a_partial_bar():
    assert last_closed_session(_ny(2026, 10, 1, 15, 59)) == date(2026, 9, 30)
    assert last_closed_session(_ny(2026, 10, 1, 17, 59)) == date(2026, 9, 30)
    assert last_closed_session(_ny(2026, 10, 1, 18, 0)) == date(2026, 10, 1)


class FakeYahoo:
    """Serves random-walk bars as yfinance-shaped frames, INCLUDING a partial bar for
    'today', and counts downloads."""

    def __init__(self, last_day: date):
        self.calls = 0
        self.bars = {s: [b for b in random_bars(s, 700, seed=200 + i, start=last_day - timedelta(days=699))]
                     for i, s in enumerate(["SPY", "QQQ"])}

    def __call__(self, symbol, start, end):
        self.calls += 1
        rows = [b for b in self.bars[symbol] if start <= b.date <= end + timedelta(days=1)]
        idx = pd.DatetimeIndex([pd.Timestamp(b.date, tz="America/New_York") for b in rows])
        return pd.DataFrame({"Open": [float(b.open) for b in rows], "High": [float(b.high) for b in rows],
                             "Low": [float(b.low) for b in rows], "Close": [float(b.close) for b in rows]},
                            index=idx)


def test_daily_job_is_idempotent_and_drops_todays_partial_bar(tmp_path):
    today = date(2026, 10, 1)
    fake = FakeYahoo(last_day=today)  # has a bar dated today
    now = _ny(2026, 10, 1, 11, 0)  # market still open
    paper_start = today - timedelta(days=200)

    r1 = run_daily("sma50_200", paper_start, tmp_path, now, ["SPY", "QQQ"], fetch=fake)
    assert r1.as_of == date(2026, 9, 30) and r1.fetched
    assert "2026-10-01" not in r1.prices_file.read_text()  # partial bar never stored

    r2 = run_daily("sma50_200", paper_start, tmp_path, now, ["SPY", "QQQ"], fetch=fake)
    assert not r2.fetched and fake.calls == 2  # second run reused the frozen prices (2 symbols, 1 fetch)
    assert r2.result == r1.result
    assert r2.signals_file.read_bytes() == r1.signals_file.read_bytes()
    conn = storage.connect(r2.db_file)
    assert storage.load_fills(conn) == r1.result.fills
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == len(r1.result.alerts)
    conn.close()
