"""Indicators and signal rules (M3). The core property: no lookahead."""

from datetime import timedelta
from decimal import Decimal as D

import pandas as pd
import pytest
from conftest import START, random_bars

from trading_lab import indicators as ind
from trading_lab.models import Bar
from trading_lab.rules import (STRATEGIES, DonchianBreakout, SmaCross, SmaCrossWithFilter,
                               signal_rows)
from trading_lab.sources import CsvSignalSource, InMemoryPriceSource, write_signals_csv

RULES = [SmaCrossWithFilter(50, 200), SmaCross(50, 100), DonchianBreakout(100),
         SmaCross(5, 20), DonchianBreakout(10)]


def bar(i, o, h, low, c, sym="X"):
    return Bar(symbol=sym, date=START + timedelta(days=i), open=D(o), high=D(h), low=D(low), close=D(c))


# --- indicators --------------------------------------------------------------------

def test_sma_values_and_warmup():
    assert ind.sma([D(1), D(2), D(3), D(4)], 3) == [None, None, D(2), D(3)]


def test_true_range_counts_the_overnight_gap():
    bars = [bar(0, "10", "11", "9", "10"), bar(1, "14", "15", "13", "14")]  # gaps up 10 -> 14
    assert ind.true_range(bars) == [D(2), D(5)]  # 15 - previous close 10, not 15 - 13


def test_band_excludes_the_current_bar():
    highs = [D(1), D(5), D(3), D(9)]
    assert ind.highest_before(highs, 2) == [None, None, D(5), D(5)]  # index 3 does not see its own 9
    assert ind.lowest_before(highs, 2) == [None, None, D(1), D(3)]


def test_donchian_fires_on_close_above_previous_highs():
    # 10 bars ranging 99..101, then a bar whose close (103) clears every previous high.
    bars = [bar(i, "100", "101", "99", "100") for i in range(10)] + [bar(10, "100", "104", "100", "103")]
    (entry,) = list(DonchianBreakout(10).events(bars))
    assert entry[:2] == (10, "entry_long")
    # Had the band included today's own high (104), the close (103) could never be above it.


def test_sma_cross_fires_once_on_the_crossing_day():
    closes = [10] * 5 + [9] * 5 + [12] * 5  # SMA(2) vs SMA(4): down, then up
    bars = [bar(i, str(c), str(c), str(c), str(c)) for i, c in enumerate(closes)]
    events = [(i, s) for i, s, _ in SmaCross(2, 4).events(bars)]
    # i=5: SMA2 9.5 < SMA4 9.75 (were equal at 10): exit. i=10: SMA2 10.5 > SMA4 9.75
    # (were equal at 9): entry. Nothing fires on the days in between.
    assert events == [(5, "exit_long"), (10, "entry_long")]


# --- no lookahead -----------------------------------------------------------------

@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.name)
def test_no_lookahead_signals_do_not_change_when_the_future_is_removed(rule):
    """Signals up to day T must be identical whether or not the bars after T exist.

    A peek at bar i+1 only shows when bar i is the LAST bar, so every cutoff is
    tried, not a sample: a sampled version of this test missed a deliberately
    planted one-bar peek in the SMA rules."""
    bars = random_bars("X", 450, seed=7)
    full = [(i, s, e) for i, s, e in rule.events(bars)]
    assert full, "scenario must produce signals"
    for cut in range(201, len(bars) + 1):
        truncated = [(i, s, e) for i, s, e in rule.events(bars[:cut])]
        assert truncated == [x for x in full if x[0] < cut], f"lookahead at cutoff {cut}"


@pytest.mark.parametrize("name,fn", [
    ("sma20", lambda bars: ind.sma([b.close for b in bars], 20)),
    ("atr10", lambda bars: ind.atr(bars, 10)),
    ("highest_before20", lambda bars: ind.highest_before([b.high for b in bars], 20)),
    ("lowest_before20", lambda bars: ind.lowest_before([b.low for b in bars], 20)),
])
def test_no_lookahead_in_indicators(name, fn):
    """indicator(bars[:k]) must equal indicator(bars)[:k] for every k."""
    bars = random_bars("X", 120, seed=9)
    full = fn(bars)
    for k in range(1, len(bars) + 1):
        assert fn(bars[:k]) == full[:k], f"{name} changes at k={k}"


# --- independent cross-check against pandas -------------------------------------------

def _frame(bars):
    return pd.DataFrame({"high": [float(b.high) for b in bars], "low": [float(b.low) for b in bars],
                         "close": [float(b.close) for b in bars]})


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_sma_rules_match_a_pandas_implementation(seed):
    bars = random_bars("X", 900, seed=seed)
    df = _frame(bars)
    f, s = df.close.rolling(50).mean(), df.close.rolling(100).mean()
    up = (f > s) & (f.shift(1) <= s.shift(1))
    down = (f < s) & (f.shift(1) >= s.shift(1))
    expected = sorted([(i, "entry_long") for i in df.index[up]] + [(i, "exit_long") for i in df.index[down]])
    assert [(i, sig) for i, sig, _ in SmaCross(50, 100).events(bars)] == expected

    f50, s200 = df.close.rolling(50).mean(), df.close.rolling(200).mean()
    c = df.close
    up = (c > f50) & (c.shift(1) <= f50.shift(1)) & (f50 > s200)
    down = (c < f50) & (c.shift(1) >= f50.shift(1)) & s200.notna()
    expected = sorted([(i, "entry_long") for i in df.index[up]] + [(i, "exit_long") for i in df.index[down]])
    assert [(i, sig) for i, sig, _ in SmaCrossWithFilter(50, 200).events(bars)] == expected


@pytest.mark.parametrize("seed", [4, 5])
def test_donchian_matches_a_pandas_implementation(seed):
    bars = random_bars("X", 900, seed=seed)
    df = _frame(bars)
    upper = df.high.shift(1).rolling(100).max()
    lower = df.low.shift(1).rolling(100).min()
    up, down = df.close > upper, (df.close < lower) & ~(df.close > upper)
    expected = sorted([(i, "entry_long") for i in df.index[up]] + [(i, "exit_long") for i in df.index[down]])
    assert [(i, sig) for i, sig, _ in DonchianBreakout(100).events(bars)] == expected


# --- signal rows and the CSV round trip ---------------------------------------------------

def test_signal_rows_window_warmup_and_csv_round_trip(tmp_path):
    bars = random_bars("AAA", 600, seed=11) + random_bars("BBB", 600, seed=12)
    prices = InMemoryPriceSource(bars)
    start, end = START + timedelta(days=300), START + timedelta(days=550)
    rows = signal_rows(SmaCross(50, 100), prices, start=start, end=end)
    assert rows and all(start.isoformat() <= r["bar_time"] <= end.isoformat() for r in rows)
    assert all("atr10" in r["indicators"] for r in rows)
    assert [(r["bar_time"], r["symbol"]) for r in rows] == sorted((r["bar_time"], r["symbol"]) for r in rows)

    path = tmp_path / "signals.csv"
    write_signals_csv(rows, path)
    back = [a.fields for a in CsvSignalSource(path).alerts()]
    assert [D(f["indicators"]["atr10"]) for f in back] == [r["indicators"]["atr10"] for r in rows]


def test_strategy_registry():
    assert STRATEGIES["sma50_200"].rule.name == "sma50_cross_up_sma200_filter"  # spec name
    assert STRATEGIES["sma50_200"].stop_atr_multiple is None
    assert STRATEGIES["sma50_100_atr"].stop_atr_multiple == D("4")
    assert STRATEGIES["donchian100_atr"].stop_atr_multiple == D("4")
