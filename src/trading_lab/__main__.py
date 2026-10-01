"""CLI.

    # download adjusted daily bars once and freeze them to a file
    uv run python -m trading_lab fetch-prices --symbols SPY QQQ AAPL MSFT NVDA \
        --start 2024-01-01 --end 2026-09-30 --out prices.csv

    # replay signals against the frozen prices into a fresh SQLite file
    uv run python -m trading_lab replay --signals s.csv --prices prices.csv --db run.sqlite
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone

from . import storage
from .engine import run
from .sources import CsvPriceSource, CsvSignalSource

DEFAULT_SYMBOLS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]


def _replay(args: argparse.Namespace) -> int:
    result = run(CsvSignalSource(args.signals).alerts(), CsvPriceSource(args.prices))
    conn = storage.connect(args.db)
    storage.save_result(conn, result, received_at=datetime.now(timezone.utc).isoformat())
    conn.close()

    status = {s: sum(a.status == s for a in result.alerts) for s in ("accepted", "rejected", "duplicate")}
    stops = sum(o.origin == "stop" and o.status == "filled" for o in result.orders)
    print(f"alerts: {status}")
    print(f"decisions: {len(result.decisions)}  orders: {len(result.orders)}  "
          f"fills: {len(result.fills)}  stop exits: {stops}")
    print(f"cash: {result.cash:.2f}")
    for pos in result.positions.values():
        print(f"  {pos.symbol}: {pos.qty} @ {pos.avg_price:.4f}  stop {pos.stop_price:.4f}")
    if result.snapshots:
        last = result.snapshots[-1]
        print(f"equity on {last.date}: {last.equity:.2f}  ({len(result.snapshots)} daily snapshots)")
    return 0


def _fetch_prices(args: argparse.Namespace) -> int:
    from .yfinance_source import YFinancePriceSource

    src = YFinancePriceSource(args.symbols, date.fromisoformat(args.start), date.fromisoformat(args.end))
    src.write_csv(args.out)
    days = src.trading_days()
    print(f"wrote {sum(1 for _ in src.bars())} bars, {days[0]} .. {days[-1]} -> {args.out}")
    if src.dropped:
        print(f"dropped {len(src.dropped)} rows with missing prices: {src.dropped[:5]}")
    if src.repaired:
        print(f"widened high/low on {len(src.repaired)} rows: {src.repaired[:5]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="trading_lab")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("replay", help="replay signals CSV into a new SQLite DB")
    r.add_argument("--signals", required=True)
    r.add_argument("--prices", required=True)
    r.add_argument("--db", required=True)
    r.set_defaults(func=_replay)

    f = sub.add_parser("fetch-prices", help="download adjusted daily bars (yfinance) to a CSV")
    f.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    f.add_argument("--start", required=True)
    f.add_argument("--end", required=True)
    f.add_argument("--out", required=True)
    f.set_defaults(func=_fetch_prices)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
