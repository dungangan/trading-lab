"""CLI.

    # download adjusted daily bars once and freeze them to a file
    uv run python -m trading_lab fetch-prices --symbols SPY QQQ AAPL MSFT NVDA \
        --start 2024-01-01 --end 2026-09-30 --out prices.csv

    # replay signals against the frozen prices into a fresh SQLite file
    uv run python -m trading_lab replay --signals s.csv --prices prices.csv --db run.sqlite

    # backtest all strategies vs buy & hold (indicators warm up on bars before --start)
    uv run python -m trading_lab backtest --prices prices.csv --start 2006-01-03 --end 2026-09-30

    # live paper portfolios, once per day after 18:00 New York time
    uv run python -m trading_lab live --paper-start 2026-10-02   # first run
    uv run python -m trading_lab live                            # every day after
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from pathlib import Path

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


def _signals(args: argparse.Namespace) -> int:
    from .rules import STRATEGIES, signal_rows
    from .sources import write_signals_csv

    rows = signal_rows(STRATEGIES[args.strategy].rule, CsvPriceSource(args.prices),
                       start=_day(args.start), end=_day(args.end))
    write_signals_csv(rows, args.out)
    print(f"wrote {len(rows)} signals -> {args.out}")
    return 0


def _backtest(args: argparse.Namespace) -> int:
    from .backtest import format_report, run_backtest
    from .rules import STRATEGIES

    prices = CsvPriceSource(args.prices)
    keys = args.strategy or list(STRATEGIES)
    results = [run_backtest(STRATEGIES[k], prices, date.fromisoformat(args.start),
                            date.fromisoformat(args.end)) for k in keys]
    print(format_report(results))
    return 0


def _live(args: argparse.Namespace) -> int:
    from .daily import run_live

    r = run_live(Path(args.data_dir), datetime.now(timezone.utc),
                 paper_start=_day(args.paper_start), symbols=args.symbols)
    print(f"as of {r.as_of} (previous run: {r.previous_as_of or 'none'}): "
          f"{r.new_bars} new bars, {r.new_actions} new splits/dividends")
    for p in r.portfolios:
        res = p.result
        equity = res.snapshots[-1].equity if res.snapshots else res.cash
        pos = ", ".join(f"{s} {q.qty} (stop {q.stop_price})" for s, q in sorted(res.positions.items()))
        pending = [f"{o.side} {o.symbol}" for o in res.orders if o.status == "pending"]
        print(f"  {p.key:16} equity {equity:10.2f}  new signals {p.new_signals}  "
              f"positions: {pos or 'none'}  pending: {', '.join(pending) or 'none'}")
    return 0


def _day(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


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

    from .rules import STRATEGIES
    strategies = list(STRATEGIES)

    s = sub.add_parser("signals", help="write a strategy's signals over a price CSV")
    s.add_argument("--prices", required=True)
    s.add_argument("--strategy", choices=strategies, required=True)
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--out", required=True)
    s.set_defaults(func=_signals)

    b = sub.add_parser("backtest", help="backtest strategies vs buy & hold over a price CSV")
    b.add_argument("--prices", required=True)
    b.add_argument("--strategy", choices=strategies, action="append",
                   help="repeatable; default: all strategies")
    b.add_argument("--start", required=True)
    b.add_argument("--end", required=True)
    b.set_defaults(func=_backtest)

    d = sub.add_parser("live", help="idempotent daily run of all live paper portfolios")
    d.add_argument("--paper-start", help="first run only")
    d.add_argument("--data-dir", default="data")
    d.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS, help="first run only")
    d.set_defaults(func=_live)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
