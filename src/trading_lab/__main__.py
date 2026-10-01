"""CLI: replay a CSV of signals against a CSV of prices into a fresh SQLite file.

    uv run python -m trading_lab replay --signals s.csv --prices p.csv --db run.sqlite
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from . import storage
from .engine import run
from .sources import CsvPriceSource, CsvSignalSource


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="trading_lab")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="replay signals CSV into a new SQLite DB")
    r.add_argument("--signals", required=True)
    r.add_argument("--prices", required=True)
    r.add_argument("--db", required=True)
    args = p.parse_args(argv)

    result = run(CsvSignalSource(args.signals).alerts(), CsvPriceSource(args.prices))
    conn = storage.connect(args.db)
    storage.save_result(conn, result, received_at=datetime.now(timezone.utc).isoformat())
    conn.close()

    status = {s: sum(a.status == s for a in result.alerts) for s in ("accepted", "rejected", "duplicate")}
    print(f"alerts: {status}")
    print(f"decisions: {len(result.decisions)}  orders: {len(result.orders)}  fills: {len(result.fills)}")
    print(f"cash: {result.cash:.2f}")
    for pos in result.positions.values():
        print(f"  {pos.symbol}: {pos.qty} @ {pos.avg_price:.4f}  stop {pos.stop_price:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
