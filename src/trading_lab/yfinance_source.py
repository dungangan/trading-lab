"""yfinance PriceSource (spec 7, M2): daily bars, split- and dividend-adjusted.

Adjusted history is NOT stable: every new dividend or split re-scales all
earlier bars. Replaying against a live download would therefore give a
different portfolio next month. So this source is used to FETCH, and the
result is frozen with `write_csv()`; replays always read that frozen file
through CsvPriceSource. Same file in, same portfolio out.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from .models import Bar, CorporateAction
from .sources import InMemoryPriceSource

PRICE_QUANTUM = Decimal("0.0001")

# fetch(symbol, start, end_inclusive) -> pandas DataFrame with Open/High/Low/Close
# columns and a DatetimeIndex. Injected so tests never touch the network.
Fetcher = Callable[[str, date, date], Any]


def yahoo_history(symbol: str, start: date, end: date) -> Any:
    import yfinance as yf  # imported lazily: only needed when actually downloading

    return yf.Ticker(symbol).history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),  # yfinance's end is exclusive
        interval="1d",
        auto_adjust=True,  # OHLC adjusted for splits and dividends
        actions=True,  # plus Dividends / Stock Splits columns, used by the live ledger
    )


def _price(v: Any) -> Decimal | None:
    f = float(v)
    if math.isnan(f) or f <= 0:
        return None
    return Decimal(repr(f)).quantize(PRICE_QUANTUM)


class YFinancePriceSource(InMemoryPriceSource):
    def __init__(self, symbols: Iterable[str], start: date, end: date,
                 fetch: Fetcher = yahoo_history):
        bars: list[Bar] = []
        # Data-quality notes, so nothing is fixed silently.
        self.dropped: list[tuple[str, date]] = []   # rows with missing / non-positive prices
        self.repaired: list[tuple[str, date]] = []  # high/low widened to contain open/close
        self.actions: list[CorporateAction] = []  # splits and dividends, by ex-date
        for sym in symbols:
            df = fetch(sym, start, end)
            if df is None or len(df) == 0:
                raise ValueError(f"no price data for {sym} between {start} and {end}")
            for ts, row in df.iterrows():
                day = ts.date()  # exchange-local trading date
                for col, kind in (("Stock Splits", "split"), ("Dividends", "dividend")):
                    v = _price(row[col]) if col in row else None
                    if v is not None:
                        self.actions.append(CorporateAction(symbol=sym, date=day, kind=kind,
                                                            value=v.normalize()))
                o, h, l, c = (_price(row[k]) for k in ("Open", "High", "Low", "Close"))
                if None in (o, h, l, c):
                    self.dropped.append((sym, day))
                    continue
                # Adjustment + rounding can push open/close a hair outside high/low.
                hi, lo = max(o, h, c), min(o, l, c)
                if (hi, lo) != (h, l):
                    self.repaired.append((sym, day))
                bars.append(Bar(symbol=sym, date=day, open=o, high=hi, low=lo, close=c))
        super().__init__(bars)
