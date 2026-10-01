"""yfinance source with a fake fetcher: no network in tests."""

from datetime import date
from decimal import Decimal as D

import pandas as pd
import pytest

from trading_lab.sources import CsvPriceSource
from trading_lab.yfinance_source import YFinancePriceSource


def frame(rows):
    idx = pd.DatetimeIndex([pd.Timestamp(d, tz="America/New_York") for d, *_ in rows])
    return pd.DataFrame([r[1:] for r in rows], index=idx,
                        columns=["Open", "High", "Low", "Close", "Volume"])


FAKE = {
    "SPY": frame([
        ("2026-09-28", 600.123456, 602.0, 599.5, 601.25, 1000),
        ("2026-09-29", float("nan"), 603.0, 600.0, 602.0, 1000),  # missing open -> dropped
        ("2026-09-30", 601.0, 600.9, 599.0, 600.5, 1000),   # open above high -> widened
    ]),
    "QQQ": frame([("2026-09-29", 500.0, 505.0, 498.0, 503.0, 1000)]),
}


def fake_fetch(symbol, start, end):
    return FAKE[symbol]


def test_converts_rounds_and_flags_data_issues():
    src = YFinancePriceSource(["SPY", "QQQ"], date(2026, 9, 28), date(2026, 9, 30), fetch=fake_fetch)
    b = src.bar("SPY", date(2026, 9, 28))
    assert b.open == D("600.1235")  # 4 decimals, from Decimal not float arithmetic
    assert b.close == D("601.25")
    assert src.bar("SPY", date(2026, 9, 29)) is None
    assert src.dropped == [("SPY", date(2026, 9, 29))]
    assert src.repaired == [("SPY", date(2026, 9, 30))]
    assert src.bar("SPY", date(2026, 9, 30)).high == D("601")
    assert src.trading_days() == [date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30)]


def test_frozen_csv_reads_back_identically(tmp_path):
    src = YFinancePriceSource(["SPY", "QQQ"], date(2026, 9, 28), date(2026, 9, 30), fetch=fake_fetch)
    path = tmp_path / "prices.csv"
    src.write_csv(path)
    assert list(CsvPriceSource(path).bars()) == list(src.bars())


def test_empty_download_is_an_error():
    with pytest.raises(ValueError, match="no price data"):
        YFinancePriceSource(["XXX"], date(2026, 9, 28), date(2026, 9, 30),
                            fetch=lambda *a: pd.DataFrame())
