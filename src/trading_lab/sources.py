"""Source interfaces (spec 7, "Source independence") and the M1 offline implementations.

The engine only sees these protocols. It knows nothing about TradingView,
yfinance or any market.

Corporate actions: prices are expected to be split- and dividend-adjusted.
The CSV source trusts the file; the yfinance source requests adjusted data
(auto_adjust=True) and is frozen to CSV before any replay. Mixing adjusted
signals with unadjusted prices would silently corrupt fills, so both must come
from the same basis.
"""

from __future__ import annotations

import csv
import json
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from .models import Bar


@dataclass(frozen=True)
class RawAlert:
    """An alert exactly as received, before any validation (spec 4: store raw first)."""

    raw_payload: str
    fields: dict[str, Any] | None  # None if the payload could not even be parsed


class SignalSource(Protocol):
    def alerts(self) -> Iterator[RawAlert]: ...


class PriceSource(Protocol):
    def bar(self, symbol: str, day: date) -> Bar | None:
        """The bar for exactly this day, or None if the symbol did not trade."""

    def next_bar(self, symbol: str, after: date) -> Bar | None:
        """First bar strictly after `after` (the next trading day), or None."""

    def last_bar_on_or_before(self, symbol: str, day: date) -> Bar | None: ...

    def trading_days(self) -> list[date]:
        """Sorted union of all days with at least one bar."""


# --- CSV signal replay ------------------------------------------------------------

SIGNAL_COLUMNS = ("symbol", "timeframe", "bar_time", "close", "signal", "rule")


class CsvSignalSource:
    """Replays alerts from a CSV with columns: symbol,timeframe,bar_time,close,signal,rule
    and optionally `secret` and `indicators` (a JSON object). Empty cells are dropped,
    unknown columns are passed through so that strict validation rejects them.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def alerts(self) -> Iterator[RawAlert]:
        with self.path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                raw = json.dumps(row, sort_keys=True)
                fields: dict[str, Any] = {
                    k: v for k, v in row.items() if k is not None and v not in (None, "")
                }
                if None in row:  # more cells than headers: malformed row
                    yield RawAlert(raw_payload=raw, fields=None)
                    continue
                if "indicators" in fields:
                    try:
                        fields["indicators"] = json.loads(fields["indicators"])
                    except json.JSONDecodeError:
                        yield RawAlert(raw_payload=raw, fields=None)
                        continue
                yield RawAlert(raw_payload=raw, fields=fields)


def write_signals_csv(rows: Iterable[dict[str, Any]], path: str | Path) -> None:
    """Write signal rows in the format CsvSignalSource reads back exactly.
    Numbers are written as strings, so Decimals round-trip without float error."""
    with Path(path).open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([*SIGNAL_COLUMNS, "indicators"])
        for r in rows:
            ind = r.get("indicators")
            w.writerow([*(r[c] for c in SIGNAL_COLUMNS),
                        json.dumps({k: str(v) for k, v in ind.items()}, sort_keys=True) if ind else ""])


class ListSignalSource:
    """In-memory source, mostly for tests."""

    def __init__(self, rows: Iterable[dict[str, Any]]):
        self.rows = list(rows)

    def alerts(self) -> Iterator[RawAlert]:
        for row in self.rows:
            yield RawAlert(raw_payload=json.dumps(row, sort_keys=True, default=str), fields=dict(row))


# --- offline price sources --------------------------------------------------------


class InMemoryPriceSource:
    def __init__(self, bars: Iterable[Bar]):
        self._by_symbol: dict[str, list[Bar]] = {}
        for b in bars:
            self._by_symbol.setdefault(b.symbol, []).append(b)
        for sym, lst in self._by_symbol.items():
            lst.sort(key=lambda b: b.date)
            days = [b.date for b in lst]
            if len(days) != len(set(days)):
                raise ValueError(f"duplicate bars for {sym}")
        self._days = {s: [b.date for b in lst] for s, lst in self._by_symbol.items()}

    def bar(self, symbol: str, day: date) -> Bar | None:
        days = self._days.get(symbol, [])
        i = bisect_right(days, day) - 1
        if i >= 0 and days[i] == day:
            return self._by_symbol[symbol][i]
        return None

    def next_bar(self, symbol: str, after: date) -> Bar | None:
        days = self._days.get(symbol, [])
        i = bisect_right(days, after)
        return self._by_symbol[symbol][i] if i < len(days) else None

    def last_bar_on_or_before(self, symbol: str, day: date) -> Bar | None:
        days = self._days.get(symbol, [])
        i = bisect_right(days, day) - 1
        return self._by_symbol[symbol][i] if i >= 0 else None

    def trading_days(self) -> list[date]:
        return sorted({d for days in self._days.values() for d in days})

    def bars(self) -> Iterator[Bar]:
        for sym in sorted(self._by_symbol):
            yield from self._by_symbol[sym]

    def symbols(self) -> list[str]:
        return sorted(self._by_symbol)

    def clipped(self, start: date | None = None, end: date | None = None) -> InMemoryPriceSource:
        """The same prices restricted to [start, end]."""
        return InMemoryPriceSource(b for b in self.bars()
                                   if (start is None or b.date >= start) and (end is None or b.date <= end))

    def write_csv(self, path: str | Path) -> None:
        """Freeze these prices to a file that CsvPriceSource reads back bar-for-bar."""
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["symbol", "date", "open", "high", "low", "close"])
            for b in self.bars():
                w.writerow([b.symbol, b.date.isoformat(), b.open, b.high, b.low, b.close])


class CsvPriceSource(InMemoryPriceSource):
    """CSV with columns: symbol,date,open,high,low,close (adjusted prices)."""

    def __init__(self, path: str | Path):
        with Path(path).open(newline="", encoding="utf-8") as f:
            bars = [
                Bar(
                    symbol=r["symbol"],
                    date=date.fromisoformat(r["date"]),
                    open=Decimal(r["open"]),
                    high=Decimal(r["high"]),
                    low=Decimal(r["low"]),
                    close=Decimal(r["close"]),
                )
                for r in csv.DictReader(f)
            ]
        super().__init__(bars)
