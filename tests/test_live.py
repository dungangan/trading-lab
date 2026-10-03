"""Live paper trading (append-only ledgers), splits and dividends."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pandas as pd
from conftest import flat_bars, random_bars, sig

from trading_lab import storage
from trading_lab.live import last_closed_session, run_live
from trading_lab.engine import equity_from_log, rebuild_from_fills, run
from trading_lab.models import Bar, CorporateAction
from trading_lab.sources import InMemoryPriceSource, ListSignalSource


def ny(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def test_last_closed_session_never_uses_a_partial_bar():
    d = date(2026, 10, 1)
    assert last_closed_session(ny(d, 15, 59)) == date(2026, 9, 30)
    assert last_closed_session(ny(d, 17, 59)) == date(2026, 9, 30)
    assert last_closed_session(ny(d, 18, 0)) == d


# --- splits and dividends in the engine ---------------------------------------------------

def test_split_multiplies_shares_and_divides_stop_and_equity_is_continuous(day):
    # Buy 19 @ 100.05 on day 1 (stop 92.04). 2:1 split before day 3's open: raw prices halve.
    bars = flat_bars("SPY", 3) + flat_bars("SPY", 3, price="50", start=day(3))
    split = CorporateAction(symbol="SPY", date=day(3), kind="split", value=D("2"))
    res = run(ListSignalSource([sig("SPY", day(0))]).alerts(), InMemoryPriceSource(bars), actions=[split])
    pos = res.positions["SPY"]
    assert (pos.qty, pos.stop_price) == (38, D("46.02"))
    assert not any(o.origin == "stop" for o in res.orders)  # the price "drop" is not a stop
    eq = [s.equity for s in res.snapshots]
    assert eq[2] == eq[3]  # 19 x 100 before == 38 x 50 after
    assert res.applied_actions[0].qty_after == 38
    assert rebuild_from_fills(res.fills, actions=[split]) == (res.cash, res.positions)
    assert equity_from_log(res.fills, InMemoryPriceSource(bars), day(4), actions=[split]) == res.snapshots[4]


def test_pending_exit_sells_post_split_share_count(day):
    bars = flat_bars("SPY", 3) + flat_bars("SPY", 3, price="50", start=day(3))
    split = CorporateAction(symbol="SPY", date=day(3), kind="split", value=D("2"))
    res = run(ListSignalSource([sig("SPY", day(0)), sig("SPY", day(2), "exit_long")]).alerts(),
              InMemoryPriceSource(bars), actions=[split])
    sell = res.fills[-1]
    assert (sell.side, sell.qty, sell.fill_date, sell.raw_price) == ("SELL", 38, day(3), D("50"))
    assert res.positions == {}


def test_dividend_is_credited_on_ex_date_only_for_held_shares(day):
    bars = flat_bars("SPY", 5)
    divs = [CorporateAction(symbol="SPY", date=day(3), kind="dividend", value=D("1.25")),
            CorporateAction(symbol="QQQ", date=day(3), kind="dividend", value=D("9"))]  # not held
    with_div = run(ListSignalSource([sig("SPY", day(0))]).alerts(), InMemoryPriceSource(bars), actions=divs)
    without = run(ListSignalSource([sig("SPY", day(0))]).alerts(), InMemoryPriceSource(bars))
    assert with_div.cash - without.cash == 19 * D("1.25")
    assert rebuild_from_fills(with_div.fills, actions=divs) == (with_div.cash, with_div.positions)


# --- the live job --------------------------------------------------------------------------

class FakeYahoo:
    """Serves ADJUSTED bars as of the download day, the way Yahoo does: every later
    dividend scales all earlier bars down. Also sends a partial bar for 'today'."""

    def __init__(self, raw: dict[str, list[Bar]], dividends: dict[tuple[str, date], float]):
        self.raw, self.dividends, self.calls, self.today = raw, dividends, 0, None

    def __call__(self, symbol, start, end):
        self.calls += 1
        bars = [b for b in self.raw[symbol] if start <= b.date <= self.today]
        rows = []
        for i, b in enumerate(bars):
            factor = 1.0
            for (s, ex), amt in self.dividends.items():
                if s == symbol and b.date < ex <= self.today:
                    prev = next(x for x in reversed(self.raw[symbol]) if x.date < ex)
                    factor *= 1 - amt / float(prev.close)
            div = self.dividends.get((symbol, b.date), 0.0)
            rows.append((b.date, float(b.open) * factor, float(b.high) * factor, float(b.low) * factor,
                         float(b.close) * factor, div, 0.0))
        idx = pd.DatetimeIndex([pd.Timestamp(r[0], tz="America/New_York") for r in rows])
        return pd.DataFrame([r[1:] for r in rows], index=idx,
                            columns=["Open", "High", "Low", "Close", "Dividends", "Stock Splits"])


def _setup(tmp_path):
    end = date(2026, 10, 9)
    raw = {s: random_bars(s, 700, seed=300 + i, start=end - timedelta(days=699))
           for i, s in enumerate(["SPY", "QQQ"])}
    ex = date(2026, 10, 6)
    fake = FakeYahoo(raw, {("SPY", ex): 1.5})
    return fake, raw, ex


def test_live_run_is_idempotent_and_never_rewrites_history(tmp_path):
    fake, raw, ex = _setup(tmp_path)
    d1, d2 = date(2026, 10, 2), date(2026, 10, 8)
    start = d1 - timedelta(days=150)

    fake.today = d1 + timedelta(days=1)  # Yahoo already has a partial bar for d1 + 1 ...
    r1 = run_live(tmp_path, ny(d1 + timedelta(days=1), 11), fetch=fake, paper_start=start,
                  symbols=["SPY", "QQQ"], portfolios=["test_sma5_20", "sma50_200"])
    assert r1.as_of == d1  # ... which is never used
    prices1 = (tmp_path / "live" / "prices.csv").read_text()
    assert (d1 + timedelta(days=1)).isoformat() not in prices1
    fills1 = {p.key: p.result.fills for p in r1.portfolios}
    snaps1 = {p.key: p.result.snapshots for p in r1.portfolios}
    assert any(fills1.values()), "scenario must trade"

    calls = fake.calls
    again = run_live(tmp_path, ny(d1 + timedelta(days=1), 11), fetch=fake)
    assert fake.calls == calls and again.new_bars == 0  # same as_of: no download, nothing appended
    assert [p.result for p in again.portfolios] == [p.result for p in r1.portfolios]

    # A week later, after an SPY dividend: Yahoo's adjusted history for d1 and before
    # has shifted, but the ledger rows and every past fill and equity value stay put.
    fake.today = d2
    r2 = run_live(tmp_path, ny(d2, 19), fetch=fake)
    assert r2.as_of == d2 and r2.new_bars > 0 and r2.new_actions == 1
    prices2 = (tmp_path / "live" / "prices.csv").read_text()
    assert prices2.startswith(prices1)
    for p in r2.portfolios:
        assert [f for f in p.result.fills if f.fill_date <= d1] == fills1[p.key]
        assert [s for s in p.result.snapshots if s.date <= d1] == snaps1[p.key]
        conn = storage.connect(p.db_file)
        assert storage.load_fills(conn) == p.result.fills
        conn.close()
    assert "2026-10-06,dividend,1.5" in (tmp_path / "live" / "actions.csv").read_text()


def test_catch_up_over_a_dividend_writes_as_traded_prices(tmp_path):
    # First run a week late: the download is already adjusted for the SPY dividend
    # inside the catch-up window, but the ledger must hold the prices as traded.
    fake, raw, ex = _setup(tmp_path)
    d2 = date(2026, 10, 8)
    fake.today = d2
    run_live(tmp_path, ny(d2, 19), fetch=fake, paper_start=date(2026, 10, 1), symbols=["SPY", "QQQ"],
             portfolios=["sma50_200"])
    from trading_lab.sources import CsvPriceSource
    ledger = {(b.symbol, b.date): b for b in CsvPriceSource(tmp_path / "live" / "prices.csv").bars()}
    traded = {(b.symbol, b.date): b for s in raw for b in raw[s] if date(2026, 10, 1) <= b.date <= d2}
    assert ledger.keys() == traded.keys() and any(d < ex for _, d in ledger)
    for k, b in traded.items():
        for f in ("open", "high", "low", "close"):
            assert abs(getattr(ledger[k], f) - getattr(b, f)) <= D("0.0002"), (k, f)


def test_crash_between_ledger_writes_then_rerun_gives_the_clean_result(tmp_path, monkeypatch):
    import trading_lab.live as live

    fake, raw, ex = _setup(tmp_path)
    d1 = date(2026, 10, 2)
    fake.today = d1
    first = dict(paper_start=d1 - timedelta(days=150), symbols=["SPY", "QQQ"], portfolios=["test_sma5_20"])
    clean = run_live(tmp_path / "clean", ny(d1, 19), fetch=fake, **first)

    real = live._append_signals
    monkeypatch.setattr(live, "_append_signals", lambda *a: (_ for _ in ()).throw(OSError("power cut")))
    try:  # prices and actions are written, signals and the checkpoint are not
        run_live(tmp_path / "crash", ny(d1, 19), fetch=fake, **first)
    except OSError:
        pass
    monkeypatch.setattr(live, "_append_signals", real)
    retry = run_live(tmp_path / "crash", ny(d1, 19), fetch=fake, **first)
    assert retry.portfolios[0].result == clean.portfolios[0].result
    for f in ("prices.csv", "test_sma5_20/signals.csv"):
        assert (tmp_path / "crash" / "live" / f).read_bytes() == (tmp_path / "clean" / "live" / f).read_bytes()
