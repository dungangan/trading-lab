from datetime import date, timedelta
from decimal import Decimal

import pytest

from trading_lab.models import Bar
from trading_lab.sources import InMemoryPriceSource

START = date(2026, 1, 5)  # a Monday


def flat_bars(symbol: str, days: int, price: str = "100", start: date = START) -> list[Bar]:
    """Constant-price bars on consecutive calendar days (weekends don't matter to the engine)."""
    p = Decimal(price)
    return [Bar(symbol=symbol, date=start + timedelta(days=i), open=p, high=p, low=p, close=p)
            for i in range(days)]


def sig(symbol: str, day: date, signal: str = "entry_long", close: str = "100", **extra) -> dict:
    row = {"symbol": symbol, "timeframe": "1D", "bar_time": day.isoformat(), "close": close,
           "signal": signal, "rule": "sma50_cross_up_sma200_filter"}
    row.update(extra)
    return row


@pytest.fixture
def day():
    return lambda n: START + timedelta(days=n)


@pytest.fixture
def prices_factory():
    def make(*bar_lists):
        return InMemoryPriceSource([b for lst in bar_lists for b in lst])
    return make
