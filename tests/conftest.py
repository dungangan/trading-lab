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


def random_bars(symbol: str, n: int, seed: int, start: date = START, price: float = 100.0) -> list[Bar]:
    """Seeded random walk with consistent OHLC and overnight gaps. Deterministic."""
    import random

    rng = random.Random(seed)
    q = Decimal("0.0001")
    bars, close = [], price
    for i in range(n):
        o = close * (1 + rng.gauss(0, 0.006))
        c = o * (1 + rng.gauss(0.0004, 0.015))
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.005)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, 0.005)))
        O, H, L, C = (Decimal(repr(x)).quantize(q) for x in (o, h, lo, c))
        bars.append(Bar(symbol=symbol, date=start + timedelta(days=i), open=O,
                        high=max(O, H, C), low=min(O, L, C), close=C))
        close = c
    return bars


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
