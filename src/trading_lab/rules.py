"""Signal rules (spec 4a, M3) and the strategies built from them.

A rule looks at one symbol's daily bars and emits `entry_long` / `exit_long`
signals dated on the bar whose CLOSE triggered them. Indicators at bar i use
bars up to i only. The engine then fills at the next trading day's open, so
the signal never trades on information it could not have had.

Rules emit events, not states: a crossing fires once, on the day it happens.
The engine ignores an entry while a position is open and an exit while flat.

Strategies (spec 12, 2026-10-01, chosen by the owner):
- sma50_200      spec baseline. Close crosses above SMA50 while SMA50 > SMA200;
                 exit when close crosses below SMA50. Fixed 8% stop.
- sma50_100_atr  from the owner's notes (Covel, Trend Following): SMA50 crosses
                 above SMA100; exit when it crosses back below. Long only, so the
                 original's short side is dropped. Stop 4 x ATR(10) below the fill.
- donchian100_atr  from the owner's notes (Covel): close above the highest high of
                 the previous 100 bars; exit on a close below the lowest low of the
                 previous 100 bars. Covel enters intraday with a stop order at the
                 band; here the breakout is confirmed on the close and filled at
                 the next open. Stop 4 x ATR(10), which the notes use as the risk unit.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from . import indicators as ind
from .models import Bar, EngineConfig, RiskConfig
from .sources import InMemoryPriceSource, RawAlert

INDICATOR_QUANTUM = Decimal("0.0001")
ATR_PERIOD = 10


def _q(v: Decimal) -> Decimal:
    return v.quantize(INDICATOR_QUANTUM)


def _crossed_above(a_now, b_now, a_prev, b_prev) -> bool:
    return a_now > b_now and a_prev <= b_prev


def _crossed_below(a_now, b_now, a_prev, b_prev) -> bool:
    return a_now < b_now and a_prev >= b_prev


@dataclass(frozen=True)
class SmaCrossWithFilter:
    """Spec rule: close crosses SMA(fast), long only while SMA(fast) > SMA(slow)."""

    fast: int = 50
    slow: int = 200

    @property
    def name(self) -> str:
        return f"sma{self.fast}_cross_up_sma{self.slow}_filter"

    def events(self, bars: Sequence[Bar]) -> Iterator[tuple[int, str, dict[str, Decimal]]]:
        close = [b.close for b in bars]
        f, s, a = ind.sma(close, self.fast), ind.sma(close, self.slow), ind.atr(bars, ATR_PERIOD)
        for i in range(1, len(bars)):
            if f[i - 1] is None or s[i] is None:
                continue
            extra = {f"sma{self.fast}": f[i], f"sma{self.slow}": s[i], f"atr{ATR_PERIOD}": a[i]}
            if _crossed_above(close[i], f[i], close[i - 1], f[i - 1]) and f[i] > s[i]:
                yield i, "entry_long", extra
            elif _crossed_below(close[i], f[i], close[i - 1], f[i - 1]):
                yield i, "exit_long", extra


@dataclass(frozen=True)
class SmaCross:
    """SMA(fast) crosses SMA(slow): above = entry, below = exit."""

    fast: int = 50
    slow: int = 100

    @property
    def name(self) -> str:
        return f"sma{self.fast}_{self.slow}_cross"

    def events(self, bars: Sequence[Bar]) -> Iterator[tuple[int, str, dict[str, Decimal]]]:
        close = [b.close for b in bars]
        f, s, a = ind.sma(close, self.fast), ind.sma(close, self.slow), ind.atr(bars, ATR_PERIOD)
        for i in range(1, len(bars)):
            if s[i - 1] is None:
                continue
            extra = {f"sma{self.fast}": f[i], f"sma{self.slow}": s[i], f"atr{ATR_PERIOD}": a[i]}
            if _crossed_above(f[i], s[i], f[i - 1], s[i - 1]):
                yield i, "entry_long", extra
            elif _crossed_below(f[i], s[i], f[i - 1], s[i - 1]):
                yield i, "exit_long", extra


@dataclass(frozen=True)
class DonchianBreakout:
    """Close above the previous n bars' highest high = entry; close below the
    previous n bars' lowest low = exit. Today's own high/low is never in the band."""

    n: int = 100

    @property
    def name(self) -> str:
        return f"donchian{self.n}_breakout"

    def events(self, bars: Sequence[Bar]) -> Iterator[tuple[int, str, dict[str, Decimal]]]:
        up = ind.highest_before([b.high for b in bars], self.n)
        lo = ind.lowest_before([b.low for b in bars], self.n)
        a = ind.atr(bars, ATR_PERIOD)
        for i, b in enumerate(bars):
            if up[i] is None:
                continue
            extra = {"upper": up[i], "lower": lo[i], f"atr{ATR_PERIOD}": a[i]}
            if b.close > up[i]:
                yield i, "entry_long", extra
            elif b.close < lo[i]:
                yield i, "exit_long", extra


Rule = SmaCrossWithFilter | SmaCross | DonchianBreakout


def signal_rows(rule: Rule, prices: InMemoryPriceSource, symbols: Iterable[str] | None = None,
                start: date | None = None, end: date | None = None) -> list[dict[str, Any]]:
    """Signals in the same shape as a CSV / webhook payload, sorted by (day, symbol).

    Indicators are computed over ALL history in `prices` (so warm-up bars before
    `start` count), but only signals dated within [start, end] are returned.
    """
    by_symbol: dict[str, list[Bar]] = {}
    for b in prices.bars():
        by_symbol.setdefault(b.symbol, []).append(b)
    rows = []
    for sym in sorted(symbols or by_symbol):
        bars = by_symbol.get(sym, [])
        for i, signal, extra in rule.events(bars):
            day = bars[i].date
            if (start and day < start) or (end and day > end):
                continue
            rows.append({
                "symbol": sym, "timeframe": "1D", "bar_time": day.isoformat(),
                "close": bars[i].close, "signal": signal, "rule": rule.name,
                "indicators": {k: _q(v) for k, v in extra.items() if v is not None},
            })
    rows.sort(key=lambda r: (r["bar_time"], r["symbol"]))
    return rows


class RuleSignalSource:
    """SignalSource (spec 7) backed by a rule over prices. Rows go through the same
    validation as CSV or webhook alerts."""

    def __init__(self, rule: Rule, prices: InMemoryPriceSource, **window: Any):
        self.rows = signal_rows(rule, prices, **window)

    def alerts(self) -> Iterator[RawAlert]:
        for row in self.rows:
            yield RawAlert(raw_payload=json.dumps(row, sort_keys=True, default=str), fields=dict(row))


@dataclass(frozen=True)
class Strategy:
    key: str
    rule: Rule
    stop_atr_multiple: Decimal | None = None  # None = fixed percentage stop

    def engine_config(self, stop_tick: Decimal = Decimal("0.01"),
                      start_cash: Decimal = Decimal("10000")) -> EngineConfig:
        risk = RiskConfig(stop_tick=stop_tick, stop_atr_multiple=self.stop_atr_multiple,
                          stop_atr_key=f"atr{ATR_PERIOD}")
        return EngineConfig(start_cash=start_cash, risk=risk)


STRATEGIES: dict[str, Strategy] = {
    s.key: s for s in [
        Strategy("sma50_200", SmaCrossWithFilter(50, 200)),
        Strategy("sma50_100_atr", SmaCross(50, 100), stop_atr_multiple=Decimal("4")),
        Strategy("donchian100_atr", DonchianBreakout(100), stop_atr_multiple=Decimal("4")),
        # Plumbing test, NOT a strategy (spec 12, 2026-10-02): fast enough to trade
        # every week or two, so every part of the live pipeline runs within days.
        Strategy("test_sma5_20", SmaCross(5, 20), stop_atr_multiple=Decimal("2")),
    ]
}
