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
     price bars, new splits and dividends, new signals per portfolio. Bars and
     signal indicators are first converted back to AS-TRADED prices: when a
     run catches up several days, the download is already adjusted for a split
     or dividend inside those days, and the engine applies that action itself.
     Everything is computed before anything is written; each append skips rows
     already present and replaces the file atomically, so a crash at any point
     followed by a rerun neither loses nor duplicates rows.
  4. Each portfolio is replayed from the ledgers. Because ledger rows for past
     days never change, past fills and equity never change either (spec 12,
     2026-10-02). Splits and dividends are applied by the engine instead.
  5. A rerun for the same as_of appends nothing and gives the same result.
"""

from __future__ import annotations

import csv
import io
import json
import os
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
from .yfinance_source import PRICE_QUANTUM, Fetcher, YFinancePriceSource, yahoo_history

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


def _append_rows(path: Path, header: list[str], rows: list[list], key: int | None) -> int:
    """Append the rows whose first `key` columns are not in the file yet (key None:
    the caller already filtered); returns how many. Old content + new rows go to a
    temp file that replaces the ledger in one atomic rename, so a crash leaves
    either the old or the new file, never half a row."""
    old_text = ""
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:  # old rows kept byte for byte
            old_text = f.read()
    new = [[str(v) for v in r] for r in rows]
    if key is not None:
        seen = {tuple(r[:key]) for r in list(csv.reader(io.StringIO(old_text)))[1:]}
        new = [r for r in new if tuple(r[:key]) not in seen]
    out = io.StringIO()
    w = csv.writer(out)  # same line ending as every earlier ledger write
    if not old_text:
        w.writerow(header)
    w.writerows(new)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(old_text + out.getvalue(), encoding="utf-8", newline="")
    os.replace(tmp, path)
    return len(new)


def _append_signals(path: Path, rows: list[dict]) -> int:
    """Signal rows, skipping any (symbol, bar_time, signal) already in the ledger."""
    tmp = path.with_suffix(".new.csv")
    write_signals_csv(rows, tmp)
    with tmp.open(newline="", encoding="utf-8") as f:
        header, *lines = list(csv.reader(f))
    tmp.unlink()
    cols = [header.index(c) for c in ("symbol", "bar_time", "signal")]
    seen = set()
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            seen = {tuple(r[c] for c in cols) for r in list(csv.reader(f))[1:]}
    fresh = [r for r in lines if tuple(r[c] for c in cols) not in seen]
    return _append_rows(path, header, fresh, key=None)


def as_traded_factors(adjusted: InMemoryPriceSource, actions: list[CorporateAction],
                      after: date) -> dict[str, list[tuple[date, Decimal]]]:
    """Per symbol, (ex-date, factor) of every split/dividend dated after `after`.

    Yahoo's adjusted price for day d = traded price x the product of the factors
    of all actions with ex-date > d. A split of ratio r has factor 1/r. A
    dividend D has factor 1 - D / previous close, where that close is the
    split-adjusted traded close; it is recovered from the adjusted close by
    walking the dividends newest first.
    """
    out: dict[str, list[tuple[date, Decimal]]] = {}
    for sym in sorted({a.symbol for a in actions if a.date > after}):
        later_divs = Decimal("1")
        factors = []
        for a in sorted((a for a in actions if a.symbol == sym and a.date > after),
                        key=lambda a: a.date, reverse=True):
            if a.kind == "split":
                factors.append((a.date, 1 / a.value))
                continue
            prev = adjusted.last_bar_on_or_before(sym, a.date - timedelta(days=1))
            if prev is None:
                continue
            f = 1 - a.value / (prev.close / later_divs + a.value)
            factors.append((a.date, f))
            later_divs *= f
        out[sym] = factors
    return out


def _factor(factors: dict[str, list[tuple[date, Decimal]]], sym: str, day: date) -> Decimal:
    f = Decimal("1")
    for ex, x in factors.get(sym, []):
        if ex > day:
            f *= x
    return f


def _traded(v: Decimal, f: Decimal) -> Decimal:
    return v if f == 1 else (v / f).quantize(PRICE_QUANTUM)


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
    new_signals: dict[str, list[dict]] = {}
    if last is None or as_of > last:
        # 1. compute everything in memory
        dl = YFinancePriceSource(meta["symbols"], start - timedelta(days=LOOKBACK_DAYS), as_of, fetch=fetch)
        adjusted = dl.clipped(end=as_of)  # never a bar after as_of, even if Yahoo sent one
        first_new = start if last is None else last + timedelta(days=1)
        acts = [a for a in dl.actions if first_new <= a.date <= as_of]
        factors = as_traded_factors(adjusted, [a for a in dl.actions if a.date <= as_of], first_new)
        bar_rows = []
        for b in adjusted.bars():
            if first_new <= b.date <= as_of:
                f = _factor(factors, b.symbol, b.date)
                bar_rows.append([b.symbol, b.date.isoformat(),
                                 *(_traded(x, f) for x in (b.open, b.high, b.low, b.close))])
        for key in meta["portfolios"]:
            rows = signal_rows(STRATEGIES[key].rule, adjusted, start=first_new, end=as_of)
            for r in rows:  # close and indicators in the units of that day's traded prices
                f = _factor(factors, r["symbol"], date.fromisoformat(r["bar_time"]))
                r["close"] = _traded(Decimal(str(r["close"])), f)
                if r.get("indicators"):
                    r["indicators"] = {k: _traded(Decimal(str(v)), f) for k, v in r["indicators"].items()}
            new_signals[key] = rows
        # 2. write: every append is idempotent and atomic
        adjusted.write_csv(live / "downloads" / f"{as_of}.csv")
        new_bars = _append_rows(live / "prices.csv", ["symbol", "date", "open", "high", "low", "close"],
                                bar_rows, key=2)
        new_actions = _append_rows(live / "actions.csv", ["symbol", "date", "kind", "value"],
                                   [[a.symbol, a.date.isoformat(), a.kind, a.value] for a in acts], key=3)
        for key, rows in new_signals.items():
            _append_signals(live / key / "signals.csv", rows)
        # 3. only then the checkpoint
        meta["last_as_of"] = (max(as_of, last) if last else as_of).isoformat()
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    ledger = CsvPriceSource(live / "prices.csv")
    actions = _read_actions(live / "actions.csv")
    runs = []
    for key in meta["portfolios"]:
        strategy = STRATEGIES[key]
        sig_file = live / key / "signals.csv"
        rows = new_signals.get(key, [])
        if not sig_file.exists():
            write_signals_csv([], sig_file)
        result = run(CsvSignalSource(sig_file).alerts(), ledger, strategy.engine_config(), actions)
        db = live / key / "run.sqlite"
        db.unlink(missing_ok=True)  # derived output, rebuilt from the ledgers
        conn = storage.connect(db)
        storage.save_result(conn, result, received_at=as_of.isoformat())
        conn.close()
        runs.append(PortfolioRun(key, len(rows), db, result))
    return LiveRun(as_of, last, new_bars, new_actions, runs)
