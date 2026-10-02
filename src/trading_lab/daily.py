"""Live paper trading: the idempotent daily job (spec 4a, M3), append-only.

Layout under data/live/:
  meta.json                 paper_start, symbols, portfolios, last processed as_of
  prices.csv                price LEDGER: one row per (symbol, day), never rewritten
  actions.csv               splits and dividends by ex-date, never rewritten
  downloads/<as_of>.csv     each day's raw download, kept for audit
  <portfolio>/signals.csv   signal LEDGER of that portfolio, never rewritten
  <portfolio>/run.sqlite    derived: replay of the ledgers, rebuilt on every run

One run:
  1. as_of = the last session that closed before 18:00 New York time. A partial
     bar for today is never used.
  2. Today's download is split- and dividend-ADJUSTED. Indicators and signals
     are computed on it, so a split never looks like a crash.
  3. Only days after the last processed as_of are appended to the ledgers: new
     price bars (at that moment adjusted == traded prices), new splits and
     dividends, new signals per portfolio.
  4. Each portfolio is replayed from the ledgers. Because ledger rows for past
     days never change, past fills and equity never change either (spec 12,
     2026-10-02). Splits and dividends are applied by the engine instead.
  5. A rerun for the same as_of appends nothing and gives the same result.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from . import storage
from .engine import EngineResult, run
from .models import CorporateAction
from .rules import STRATEGIES, signal_rows
from .sources import CsvPriceSource, CsvSignalSource, InMemoryPriceSource, write_signals_csv
from .yfinance_source import Fetcher, YFinancePriceSource, yahoo_history

NEW_YORK = ZoneInfo("America/New_York")
SESSION_DONE = time(18, 0)  # well after the 16:00 close, so the daily bar is final
LOOKBACK_DAYS = 450  # calendar days of warm-up for indicators: > 200 trading days
LIVE_PORTFOLIOS = ["sma50_200", "sma50_100_atr", "donchian100_atr", "test_sma5_20"]


def last_closed_session(now: datetime) -> date:
    """Latest calendar day whose session has closed. Weekends and holidays need no
    calendar: there is simply no bar for them."""
    ny = now.astimezone(NEW_YORK)
    return ny.date() if ny.time() >= SESSION_DONE else ny.date() - timedelta(days=1)


@dataclass
class PortfolioRun:
    key: str
    new_signals: int
    db_file: Path
    result: EngineResult


@dataclass
class LiveRun:
    as_of: date
    previous_as_of: date | None
    new_bars: int
    new_actions: int
    portfolios: list[PortfolioRun]


# --- ledgers ------------------------------------------------------------------------

def _read_actions(path: Path) -> list[CorporateAction]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return [CorporateAction(symbol=r["symbol"], date=date.fromisoformat(r["date"]),
                                kind=r["kind"], value=Decimal(r["value"])) for r in csv.DictReader(f)]


def _append_csv(path: Path, header: list[str], rows: list[list]) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def _append_signals(path: Path, rows: list[dict]) -> None:
    if not path.exists():
        write_signals_csv(rows, path)
        return
    tmp = path.with_suffix(".new.csv")
    write_signals_csv(rows, tmp)
    with tmp.open(encoding="utf-8") as f:
        lines = f.readlines()[1:]  # drop the header
    with path.open("a", encoding="utf-8", newline="") as f:
        f.writelines(lines)
    tmp.unlink()


# --- the job ------------------------------------------------------------------------

def run_live(data_dir: Path, now: datetime, fetch: Fetcher = yahoo_history,
             paper_start: date | None = None, symbols: list[str] | None = None,
             portfolios: list[str] | None = None) -> LiveRun:
    live = data_dir / "live"
    meta_file = live / "meta.json"
    if meta_file.exists():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    else:
        if paper_start is None or symbols is None:
            raise ValueError("first run needs --paper-start and symbols")
        meta = {"paper_start": paper_start.isoformat(), "symbols": symbols,
                "portfolios": portfolios or LIVE_PORTFOLIOS, "last_as_of": None}
    start = date.fromisoformat(meta["paper_start"])
    last = date.fromisoformat(meta["last_as_of"]) if meta["last_as_of"] else None
    as_of = last_closed_session(now)
    if as_of < start:
        raise ValueError(f"paper trading starts {start}; last closed session is {as_of}")
    for sub in ["downloads", *meta["portfolios"]]:
        (live / sub).mkdir(parents=True, exist_ok=True)

    new_bars = new_actions = 0
    adjusted: InMemoryPriceSource | None = None
    if last is None or as_of > last:
        dl = YFinancePriceSource(meta["symbols"], start - timedelta(days=LOOKBACK_DAYS), as_of, fetch=fetch)
        adjusted = dl.clipped(end=as_of)  # never a bar after as_of, even if Yahoo sent one
        adjusted.write_csv(live / "downloads" / f"{as_of}.csv")
        first_new = start if last is None else last + timedelta(days=1)

        bars = [b for b in adjusted.bars() if first_new <= b.date <= as_of]
        _append_csv(live / "prices.csv", ["symbol", "date", "open", "high", "low", "close"],
                    [[b.symbol, b.date.isoformat(), b.open, b.high, b.low, b.close] for b in bars])
        acts = [a for a in dl.actions if first_new <= a.date <= as_of]
        _append_csv(live / "actions.csv", ["symbol", "date", "kind", "value"],
                    [[a.symbol, a.date.isoformat(), a.kind, a.value] for a in acts])
        new_bars, new_actions = len(bars), len(acts)

    ledger = CsvPriceSource(live / "prices.csv")
    actions = _read_actions(live / "actions.csv")
    runs = []
    for key in meta["portfolios"]:
        strategy = STRATEGIES[key]
        sig_file = live / key / "signals.csv"
        rows = []
        if adjusted is not None:
            rows = signal_rows(strategy.rule, adjusted, start=first_new, end=as_of)
            _append_signals(sig_file, rows)
        elif not sig_file.exists():
            write_signals_csv([], sig_file)
        result = run(CsvSignalSource(sig_file).alerts(), ledger, strategy.engine_config(), actions)
        db = live / key / "run.sqlite"
        db.unlink(missing_ok=True)  # derived output, rebuilt from the ledgers
        conn = storage.connect(db)
        storage.save_result(conn, result, received_at=as_of.isoformat())
        conn.close()
        runs.append(PortfolioRun(key, len(rows), db, result))

    meta["last_as_of"] = (max(as_of, last) if last else as_of).isoformat()
    meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return LiveRun(as_of, last, new_bars, new_actions, runs)
