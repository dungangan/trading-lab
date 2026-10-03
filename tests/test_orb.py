"""Intraday ORB: rules, fill realism and no lookahead (spec 12, 2026-10-02)."""

import random
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from trading_lab.orb import DayContext, IBar, run_orb, simulate_day

NY = ZoneInfo("America/New_York")
DAY = date(2026, 9, 14)
CTX = DayContext(prev_close=D("100"), atr14=D("4"), atr14_avg20=D("3"), first_bar_volume_avg=D("1000"))


def bars(sym, rows, day=DAY):
    """rows: (open, high, low, close[, volume]) from 09:30, one per 5 minutes."""
    t0 = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY)
    out = []
    for i, r in enumerate(rows):
        o, h, lo, c = (D(str(x)) for x in r[:4])
        out.append(IBar(sym, t0 + timedelta(minutes=5 * i), o, h, lo, c, r[4] if len(r) > 4 else 1000))
    return out


def flat_tail(price, n):
    return [(price, price, price, price)] * n


OPEN_BAR = (103, 104, 102.5, 103.5, 3000)  # gap +3%, volume 3x, range 1.5 < 0.5 x ATR 4


def test_breakout_fills_next_open_and_exits_at_target():
    b = bars("X", [OPEN_BAR, (103.5, 104.6, 103.4, 104.5), (104.6, 105, 104.5, 104.8),
                   (104.8, 109, 104.7, 108)] + flat_tail(108, 74))
    (t,) = simulate_day(DAY, {"X": b}, {"X": CTX}, D("10000")).trades
    assert t.entry_ts.time().isoformat() == "09:40:00"  # signal on the 09:35 close, filled at 09:40 open
    assert t.entry_raw == D("104.6") and t.entry_price == D("104.6") * D("1.0005")
    assert t.stop == D("102.5")
    assert t.target == t.entry_price + 2 * (t.entry_price - D("102.5"))
    assert t.qty == 19  # 1% risk wants 46 shares; the 20% position cap allows 19
    assert (t.exit_reason, t.exit_raw) == ("target", t.target)
    assert t.pnl == t.qty * t.exit_price * D("0.9995") - t.qty * t.entry_price * D("1.0005")


def test_close_above_range_is_required_not_just_a_wick():
    b = bars("X", [OPEN_BAR, (103.5, 104.9, 103.4, 103.9)] + flat_tail(103.9, 76))
    r = simulate_day(DAY, {"X": b}, {"X": CTX}, D("10000"))
    assert r.trades == [] and "no close above" in r.notes[0].reason


def test_stop_and_target_in_one_bar_assumes_the_stop():
    b = bars("X", [OPEN_BAR, (103.5, 104.6, 103.4, 104.5), (104.6, 105, 104.5, 104.8),
                   (104.8, 112, 101, 105)] + flat_tail(105, 74))
    (t,) = simulate_day(DAY, {"X": b}, {"X": CTX}, D("10000")).trades
    assert (t.exit_reason, t.exit_raw) == ("stop", D("102.5"))


def test_bar_opening_below_stop_fills_at_the_open():
    b = bars("X", [OPEN_BAR, (103.5, 104.6, 103.4, 104.5), (104.6, 105, 104.5, 104.8),
                   (101, 101.5, 100, 101)] + flat_tail(101, 74))
    (t,) = simulate_day(DAY, {"X": b}, {"X": CTX}, D("10000")).trades
    assert (t.exit_reason, t.exit_raw) == ("stop", D("101"))  # not 102.5, which never traded


def test_flat_by_the_close():
    b = bars("X", [OPEN_BAR, (103.5, 104.6, 103.4, 104.5)] + flat_tail(105, 75) + [(105, 106, 104.9, 105.5)])
    (t,) = simulate_day(DAY, {"X": b}, {"X": CTX}, D("10000")).trades
    assert t.exit_reason == "close" and t.exit_raw == D("105.5")
    assert t.exit_ts.time().isoformat() == "15:55:00"


def test_no_entry_after_11_30():
    rows = [OPEN_BAR] + flat_tail(103.5, 25) + [(103.5, 105, 103.4, 104.9)] + flat_tail(104.9, 51)
    r = simulate_day(DAY, {"X": bars("X", rows)}, {"X": CTX}, D("10000"))
    assert r.trades == []  # the first close above 104 is the 11:40 bar


@pytest.mark.parametrize("ctx,first,expected", [
    (CTX, (101, 104, 102.5, 103.5, 3000), None),  # gap +1%: not in play, no note
    (CTX, (103, 104, 102.5, 103.5, 900), "first-bar volume"),  # below the 1000 average
    (DayContext(D("100"), D("4"), D("5"), D("1000")), OPEN_BAR, "ATR14"),
    (CTX, (103, 105.5, 102.5, 103.5, 3000), "opening range"),
    (DayContext(D("100"), D("4"), D("3"), None), OPEN_BAR, "not enough volume history"),
])
def test_candidate_filters(ctx, first, expected):
    b = bars("X", [first, (103.5, 106, 103.4, 105.9)] + flat_tail(106, 76))
    r = simulate_day(DAY, {"X": b}, {"X": ctx}, D("10000"))
    assert r.trades == []
    if expected is None:
        assert r.notes == []
    else:
        assert expected in r.notes[0].reason


def test_max_three_entries_a_day_and_cash_never_negative():
    syms = ["A", "B", "C", "D"]
    day_bars = {s: bars(s, [OPEN_BAR, (103.5, 104.6, 103.4, 104.5)] + flat_tail(104.7, 76)) for s in syms}
    r = simulate_day(DAY, day_bars, {s: CTX for s in syms}, D("10000"))
    assert len(r.trades) == 3
    assert "new entries today 3 >= max 3" in next(n.reason for n in r.notes if n.symbol == "D")
    assert r.end_equity > 0


def random_session(sym, seed, day=DAY):
    rng = random.Random(seed)
    p, rows = 100 * (1 + rng.choice([-1, 1]) * rng.uniform(0.02, 0.05)), []
    for i in range(78):
        o = p
        c = o * (1 + rng.gauss(0.0003, 0.004))
        h, lo = max(o, c) * (1 + abs(rng.gauss(0, 0.002))), min(o, c) * (1 - abs(rng.gauss(0, 0.002)))
        if i == 0:
            h, lo = max(o, c) * 1.002, min(o, c) * 0.998
        rows.append((round(o, 4), round(h, 4), round(lo, 4), round(c, 4), 5000 if i == 0 else 1000))
        p = c
    return bars(sym, rows, day)


def test_no_lookahead_cutting_the_session_changes_nothing_before_the_cut():
    syms = [f"S{i}" for i in range(12)]
    full_bars = {s: random_session(s, seed=i) for i, s in enumerate(syms)}
    ctx = {s: DayContext(D("100"), D("3"), D("2"), D("1000")) for s in syms}
    # The completeness gate reads the whole session on purpose (a data filter, not
    # a decision); it is off here so a cut session is still simulated.
    full = simulate_day(DAY, full_bars, ctx, D("10000"), require_complete=False)
    assert len(full.trades) >= 3, "scenario must trade"
    t0 = full_bars["S0"][0].ts
    for k in range(2, 78):
        cut = t0 + timedelta(minutes=5 * k)
        part = simulate_day(DAY, {s: [b for b in v if b.ts < cut] for s, v in full_bars.items()}, ctx, D("10000"),
                            require_complete=False)
        done_before = [t for t in full.trades if t.exit_ts < cut and t.exit_reason != "close"]
        assert [t for t in part.trades if t.exit_reason != "close"] == done_before, f"lookahead at {cut.time()}"
        # Entries (sorted: the trade list is in exit order, and a cut moves exits to its end)
        assert sorted((t.entry_ts, t.symbol, t.entry_price, t.qty) for t in part.trades) == \
               sorted((t.entry_ts, t.symbol, t.entry_price, t.qty) for t in full.trades if t.entry_ts < cut)


def test_sessions_chain_equity():
    d2 = DAY + timedelta(days=1)
    b1 = {"X": bars("X", [OPEN_BAR, (103.5, 104.6, 103.4, 104.5), (104.6, 105, 104.5, 104.8),
                           (104.8, 109, 104.7, 108)] + flat_tail(108, 74))}
    days = run_orb([DAY, d2], {DAY: b1, d2: {}}, {DAY: {"X": CTX}})
    assert days[1].start_equity == days[0].end_equity > D("10000")
    assert days[1].end_equity == days[1].start_equity


# --- nightly ORB run: frozen sessions ------------------------------------------------------

def test_orb_live_freezes_sessions_and_reruns_identically(tmp_path):
    import pandas as pd
    from conftest import random_bars
    from trading_lab.orb_live import run_orb_live

    sessions = [date(2026, 9, 1) + timedelta(days=i) for i in range(30)]
    intraday = {s: [b for i, d in enumerate(sessions) for b in random_session(s, seed=hash((s, i)) % 10**6, day=d)]
                for s in ["AAA", "BBB"]}
    daily = {s: random_bars(s, 200, seed=7 + k, start=date(2026, 3, 1)) for k, s in enumerate(["AAA", "BBB"])}

    def f5(sym, start, end):
        rows = [b for b in intraday[sym] if start <= b.ts.date() <= end]
        return pd.DataFrame({"Open": [float(b.open) for b in rows], "High": [float(b.high) for b in rows],
                             "Low": [float(b.low) for b in rows], "Close": [float(b.close) for b in rows],
                             "Volume": [b.volume for b in rows]}, index=pd.DatetimeIndex([b.ts for b in rows]))

    def fd(sym, start, end):
        rows = [b for b in daily[sym] if start <= b.date <= end]
        return pd.DataFrame({"Open": [float(b.open) for b in rows], "High": [float(b.high) for b in rows],
                             "Low": [float(b.low) for b in rows], "Close": [float(b.close) for b in rows]},
                            index=pd.DatetimeIndex([pd.Timestamp(b.date, tz="America/New_York") for b in rows]))

    start = sessions[20]
    days, added, missing = run_orb_live(tmp_path, sessions[25], start=start, fetch_5m=f5, fetch_daily=fd,
                                       universe=["AAA", "BBB"])
    assert added == sessions[20:26] and missing == []
    frozen = (tmp_path / "live" / "orb" / "bars" / f"{sessions[20]}.csv").read_text()
    again, added2, _ = run_orb_live(tmp_path, sessions[25], fetch_5m=f5, fetch_daily=fd)
    assert added2 == [] and [d.end_equity for d in again] == [d.end_equity for d in days]
    later, added3, _ = run_orb_live(tmp_path, sessions[29], fetch_5m=f5, fetch_daily=fd)
    assert added3 == sessions[26:30]
    assert (tmp_path / "live" / "orb" / "bars" / f"{sessions[20]}.csv").read_text() == frozen
    assert [d.end_equity for d in later[:6]] == [d.end_equity for d in days]
