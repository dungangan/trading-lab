"""Idempotent daily paper-trading job (spec 4a, M3).

One run for an as-of date:
  1. as_of = the last trading session that has CLOSED (America/New_York). Before
     18:00 New York time today's bar may be partial, so it is never used.
  2. Prices from (paper_start - lookback) to as_of are fetched ONCE and frozen to
     data/prices/<as_of>.csv. A rerun for the same as_of reuses that file.
  3. The strategy's signals from paper_start to as_of are written to
     data/signals/<as_of>.csv.
  4. Those two frozen files are replayed into data/runs/<as_of>.sqlite, rebuilt
     from scratch on every run.
Running the job twice for the same day therefore gives identical files and the
same portfolio: nothing is appended twice, nothing depends on the clock beyond
choosing as_of.

Known limitation (decision pending for live operation): each as_of replays the
whole paper period on that day's adjusted prices. When a dividend re-scales
history, earlier paper fills are restated by the same small factor; the frozen
per-day files keep every version auditable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import storage
from .engine import EngineResult, run
from .rules import STRATEGIES, signal_rows
from .sources import CsvPriceSource, CsvSignalSource, write_signals_csv
from .yfinance_source import Fetcher, YFinancePriceSource, yahoo_history

NEW_YORK = ZoneInfo("America/New_York")
SESSION_DONE = time(18, 0)  # well after the 16:00 close, so the daily bar is final
LOOKBACK_DAYS = 450  # calendar days of warm-up: > 200 trading days for SMA200


def last_closed_session(now: datetime) -> date:
    """Latest calendar day whose session has closed. Weekends and holidays need no
    calendar: there is simply no bar for them, and the last bar on or before
    as_of is the last complete one."""
    ny = now.astimezone(NEW_YORK)
    return ny.date() if ny.time() >= SESSION_DONE else ny.date() - timedelta(days=1)


@dataclass
class DailyRun:
    as_of: date
    prices_file: Path
    signals_file: Path
    db_file: Path
    fetched: bool  # False when an existing frozen price file was reused
    result: EngineResult


def run_daily(strategy_key: str, paper_start: date, data_dir: Path, now: datetime,
              symbols: list[str], fetch: Fetcher = yahoo_history, refresh: bool = False) -> DailyRun:
    strategy = STRATEGIES[strategy_key]
    as_of = last_closed_session(now)
    if as_of < paper_start:
        raise ValueError(f"paper trading starts {paper_start}, last closed session is {as_of}")
    for sub in ("prices", "signals", "runs"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    prices_file = data_dir / "prices" / f"{as_of}.csv"
    fetched = refresh or not prices_file.exists()
    if fetched:
        live = YFinancePriceSource(symbols, paper_start - timedelta(days=LOOKBACK_DAYS), as_of, fetch=fetch)
        live.clipped(end=as_of).write_csv(prices_file)  # drops any bar after as_of
    prices = CsvPriceSource(prices_file)

    signals_file = data_dir / "signals" / f"{as_of}.csv"
    write_signals_csv(signal_rows(strategy.rule, prices, start=paper_start, end=as_of), signals_file)

    result = run(CsvSignalSource(signals_file).alerts(), prices.clipped(start=paper_start),
                 strategy.engine_config())
    db_file = data_dir / "runs" / f"{as_of}.sqlite"
    db_file.unlink(missing_ok=True)  # derived output, fully rebuilt from the two frozen files
    conn = storage.connect(db_file)
    # received_at is the as-of session, not the wall clock, so reruns are identical.
    storage.save_result(conn, result, received_at=as_of.isoformat())
    conn.close()
    return DailyRun(as_of, prices_file, signals_file, db_file, fetched, result)
