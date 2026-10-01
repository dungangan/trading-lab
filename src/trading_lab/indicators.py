"""Indicators over one symbol's daily bars, oldest first.

Every function returns a list aligned with its input: out[i] uses only data
up to and including index i (or strictly before i where the name says so),
and is None until enough history exists. Nothing here may read index i+1:
that would be lookahead. tests/test_rules.py checks this property directly.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from .models import Bar

Series = list[Decimal | None]


def sma(values: Sequence[Decimal], n: int) -> Series:
    """Simple moving average of values[i-n+1 .. i]."""
    out: Series = [None] * len(values)
    total = Decimal("0")
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def true_range(bars: Sequence[Bar]) -> list[Decimal]:
    """max(high - low, |high - prev close|, |low - prev close|); the first bar has no
    previous close, so its range is high - low. Overnight gaps count as range."""
    out = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b.high - b.low)
        else:
            pc = bars[i - 1].close
            out.append(max(b.high - b.low, abs(b.high - pc), abs(b.low - pc)))
    return out


def atr(bars: Sequence[Bar], n: int) -> Series:
    """Average true range: simple average of the last n true ranges (as in Covel's
    description in the owner's notes, not Wilder's smoothing)."""
    return sma(true_range(bars), n)


def highest_before(values: Sequence[Decimal], n: int) -> Series:
    """max(values[i-n .. i-1]): the n bars BEFORE i, excluding i itself."""
    return [max(values[i - n:i]) if i >= n else None for i in range(len(values))]


def lowest_before(values: Sequence[Decimal], n: int) -> Series:
    """min(values[i-n .. i-1]): the n bars BEFORE i, excluding i itself."""
    return [min(values[i - n:i]) if i >= n else None for i in range(len(values))]
