"""Data, ledgers and the nightly run for the intraday ORB portfolio.

Layout under data/live/orb/:
  meta.json               start day, universe, last run's as_of (information only)
  bars/<day>.csv          that session's 5-minute bars, frozen once
  context/<day>.csv       each symbol's pre-open context for that session, frozen once
  run.sqlite              derived: replay of all frozen sessions (trades, notes, equity)

Frozen files are never rewritten, so past ORB results never change. Yahoo keeps
about 60 days of 5-minute bars: a gap in nightly runs shorter than that is
caught up automatically; anything older is gone and is reported as missing.
Progress is the newest FROZEN session, not the date of the last run: a night
whose download failed is retried by the next run, and sessions are only ever
frozen after the newest frozen one, so an earlier session never slips in later
and changes the equity chain.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .orb import DayContext, IBar, OrbConfig, OrbDay, contexts, run_orb
from .yfinance_source import Fetcher, YFinancePriceSource, yahoo_history

NEW_YORK = ZoneInfo("America/New_York")
YAHOO_5M_DAYS = 58  # Yahoo serves roughly the last 60 calendar days of 5-minute bars
Q = Decimal("0.0001")

# Liquid, frequently gapping US stocks. A fixed list (not a live screener) so a
# backtest and the live run see the same universe; chosen in 2026, so the usual
# selection-bias caveat applies. The owner's notes say to avoid the very largest
# and very smallest names; this list leans to active mid/large caps.
UNIVERSE = ["AMD", "TSLA", "NVDA", "META", "AMZN", "NFLX", "AVGO", "PLTR", "COIN", "MSTR",
            "SMCI", "MU", "INTC", "UBER", "SHOP", "CRWD", "SNOW", "ROKU", "DKNG", "RIVN",
            "SOFI", "HOOD", "MARA", "BA", "PYPL", "NKE", "DIS", "ABNB", "ARM", "APP"]


def yahoo_intraday(symbol: str, start: date, end: date) -> Any:
    import yfinance as yf

    return yf.Ticker(symbol).history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                                     interval="5m", prepost=False, auto_adjust=True, actions=False)


def frame_to_ibars(symbol: str, df: Any) -> dict[date, list[IBar]]:
    out: dict[date, list[IBar]] = {}
    for ts, r in df.iterrows():
        vals = [float(r[k]) for k in ("Open", "High", "Low", "Close")]
        if any(v != v or v <= 0 for v in vals):  # NaN or non-positive: skip the bar
            continue
        o, h, lo, c = (Decimal(repr(v)).quantize(Q) for v in vals)
        t = ts.to_pydatetime().astimezone(NEW_YORK)
        out.setdefault(t.date(), []).append(
            IBar(symbol, t, o, max(o, h, c), min(o, lo, c), c, int(r["Volume"])))
    return out


def load(universe: Iterable[str], start: date, end: date,
         fetch_5m: Callable = yahoo_intraday, fetch_daily: Fetcher = yahoo_history
         ) -> tuple[dict[date, dict[str, list[IBar]]], dict[date, dict[str, DayContext]], list[str]]:
    """5-minute bars for [start, end] by session and symbol, the pre-open context of
    each session, and the symbols Yahoo had no data for."""
    bars_by_day: dict[date, dict[str, list[IBar]]] = {}
    ctx_by_day: dict[date, dict[str, DayContext]] = {}
    missing = []
    for sym in universe:
        try:
            df = fetch_5m(sym, start, end)
            daily = list(YFinancePriceSource([sym], start - timedelta(days=120), end, fetch=fetch_daily).bars())
        except Exception:  # unknown or delisted ticker: report, don't stop the run
            df = None
        if df is None or len(df) == 0:
            missing.append(sym)
            continue
        per_day = {d: v for d, v in frame_to_ibars(sym, df).items() if start <= d <= end}
        first_vol = {d: v[0].volume for d, v in per_day.items() if v and v[0].ts.hour == 9 and v[0].ts.minute == 30}
        for d, ctx in contexts(daily, first_vol, sorted(per_day)).items():
            ctx_by_day.setdefault(d, {})[sym] = ctx
        for d, v in per_day.items():
            bars_by_day.setdefault(d, {})[sym] = v
    return bars_by_day, ctx_by_day, missing


# --- frozen per-session files ----------------------------------------------------------

def _write_bars(path: Path, bars: dict[str, list[IBar]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "ts", "open", "high", "low", "close", "volume"])
        for sym in sorted(bars):
            for b in bars[sym]:
                w.writerow([b.symbol, b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume])


def _read_bars(path: Path) -> dict[str, list[IBar]]:
    out: dict[str, list[IBar]] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["symbol"], []).append(IBar(
                r["symbol"], datetime.fromisoformat(r["ts"]), Decimal(r["open"]), Decimal(r["high"]),
                Decimal(r["low"]), Decimal(r["close"]), int(r["volume"])))
    return out


def _write_ctx(path: Path, ctx: dict[str, DayContext]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "prev_close", "atr14", "atr14_avg20", "first_bar_volume_avg"])
        for sym in sorted(ctx):
            c = ctx[sym]
            w.writerow([sym, c.prev_close, c.atr14, c.atr14_avg20,
                        "" if c.first_bar_volume_avg is None else c.first_bar_volume_avg])


def _read_ctx(path: Path) -> dict[str, DayContext]:
    with path.open(newline="", encoding="utf-8") as f:
        return {r["symbol"]: DayContext(Decimal(r["prev_close"]), Decimal(r["atr14"]), Decimal(r["atr14_avg20"]),
                                        Decimal(r["first_bar_volume_avg"]) if r["first_bar_volume_avg"] else None)
                for r in csv.DictReader(f)}


# --- results ---------------------------------------------------------------------------

def save_orb(db: Path, days: list[OrbDay]) -> None:
    db.unlink(missing_ok=True)  # derived from the frozen files
    conn = sqlite3.connect(db)
    with conn:
        conn.executescript("""
            CREATE TABLE orb_trades (symbol TEXT, day TEXT, entry_ts TEXT, entry_raw TEXT, entry_price TEXT,
                qty INTEGER, stop TEXT, target TEXT, exit_ts TEXT, exit_raw TEXT, exit_price TEXT,
                exit_reason TEXT, commission TEXT, slippage TEXT, pnl TEXT);
            CREATE TABLE orb_notes (symbol TEXT, day TEXT, reason TEXT);
            CREATE TABLE orb_equity (day TEXT PRIMARY KEY, start_equity TEXT, end_equity TEXT);
        """)
        for d in days:
            conn.execute("INSERT INTO orb_equity VALUES (?,?,?)",
                         (d.day.isoformat(), str(d.start_equity), str(d.end_equity)))
            conn.executemany("INSERT INTO orb_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                (t.symbol, t.day.isoformat(), t.entry_ts.isoformat(), str(t.entry_raw), str(t.entry_price),
                 t.qty, str(t.stop), str(t.target), t.exit_ts.isoformat(), str(t.exit_raw), str(t.exit_price),
                 t.exit_reason, str(t.commission), str(t.slippage), str(t.pnl)) for t in d.trades])
            conn.executemany("INSERT INTO orb_notes VALUES (?,?,?)",
                             [(n.symbol, n.day.isoformat(), n.reason) for n in d.notes])
    conn.close()


def run_orb_live(data_dir: Path, as_of: date, start: date | None = None,
                 fetch_5m: Callable = yahoo_intraday, fetch_daily: Fetcher = yahoo_history,
                 cfg: OrbConfig = OrbConfig(), universe: list[str] | None = None
                 ) -> tuple[list[OrbDay], list[date], list[str]]:
    """Freeze every new completed session up to `as_of`, then replay all frozen ones.
    Returns (all session results, sessions added this run, symbols with no data)."""
    root = data_dir / "live" / "orb"
    (root / "bars").mkdir(parents=True, exist_ok=True)
    (root / "context").mkdir(parents=True, exist_ok=True)
    meta_file = root / "meta.json"
    meta = (json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists()
            else {"start": (start or as_of).isoformat(), "universe": universe or UNIVERSE, "last_day": None})
    first = date.fromisoformat(meta["start"])
    frozen = sorted(date.fromisoformat(p.stem) for p in (root / "bars").glob("*.csv"))
    last = frozen[-1] if frozen else None
    added, missing = [], []
    want_from = max(first, last + timedelta(days=1)) if last else first
    if want_from <= as_of:
        # Fetch Yahoo's whole 5-minute window: earlier sessions are needed for the
        # relative-volume context even though only the new ones are frozen.
        bars_by_day, ctx_by_day, missing = load(meta["universe"], as_of - timedelta(days=YAHOO_5M_DAYS),
                                                as_of, fetch_5m, fetch_daily)
        for d in sorted(bars_by_day):
            if not (want_from <= d <= as_of) or (root / "bars" / f"{d}.csv").exists():
                continue
            _write_bars(root / "bars" / f"{d}.csv", bars_by_day[d])
            _write_ctx(root / "context" / f"{d}.csv", ctx_by_day.get(d, {}))
            added.append(d)
        meta["last_day"] = as_of.isoformat()
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    sessions = sorted(date.fromisoformat(p.stem) for p in (root / "bars").glob("*.csv"))
    days = run_orb(sessions, {d: _read_bars(root / "bars" / f"{d}.csv") for d in sessions},
                   {d: _read_ctx(root / "context" / f"{d}.csv") for d in sessions}, cfg=cfg)
    save_orb(root / "run.sqlite", days)
    return days, added, missing
