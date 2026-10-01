"""Backtest: a strategy's signals over historical prices, through the same
engine and risk rules as paper trading (spec 9, M3 sanity check)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .engine import EngineResult, run
from .metrics import CurveStats, StrategyStats, buy_and_hold, curve_stats, strategy_stats
from .rules import RuleSignalSource, Strategy
from .sources import InMemoryPriceSource

# Split-adjusted history puts e.g. NVDA near $0.40 twenty years ago, where a
# one-cent stop grid is a 2.5% step. Backtests place stops on a finer grid.
BACKTEST_STOP_TICK = Decimal("0.0001")


@dataclass
class BacktestResult:
    strategy: Strategy
    engine: EngineResult
    stats: StrategyStats
    benchmarks: dict[str, tuple[CurveStats, float]]  # name -> (curve stats, costs)


def run_backtest(strategy: Strategy, prices: InMemoryPriceSource, start: date, end: date,
                 start_cash: Decimal = Decimal("10000"),
                 stop_tick: Decimal = BACKTEST_STOP_TICK) -> BacktestResult:
    """Indicators warm up on bars before `start`; trading happens in [start, end]."""
    signals = RuleSignalSource(strategy.rule, prices, start=start, end=end)
    window = prices.clipped(start, end)
    res = run(signals.alerts(), window, strategy.engine_config(stop_tick, start_cash))

    symbols = window.symbols()
    benchmarks = {}
    for name, syms in [("buy & hold SPY", ["SPY"]), (f"equal-weight buy & hold ({len(symbols)})", symbols)]:
        if all(s in symbols for s in syms):
            days, curve, costs = buy_and_hold(window, syms, start_cash)
            benchmarks[name] = (curve_stats(days, curve), costs)
    return BacktestResult(strategy, res, strategy_stats(res), benchmarks)


def format_report(results: list[BacktestResult]) -> str:
    def pct(x: float) -> str:
        return f"{x * 100:,.1f}%"

    lines = ["| | CAGR | Total return | Max drawdown | Trades | Win rate | Stop exits | "
             "Exposure | Turnover/yr | Costs |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        s, c = r.stats, r.stats.curve
        lines.append(f"| {r.strategy.key} | {pct(c.cagr)} | {pct(c.total_return)} | "
                     f"{pct(c.max_drawdown)} ({c.dd_peak}..{c.dd_trough}) | {len(s.trades)} "
                     f"(+{s.open_positions} open) | {pct(s.win_rate)} | {s.stop_exits} | "
                     f"{pct(s.exposure)} | {s.turnover:.2f}x | ${s.costs:,.0f} |")
    for name, (c, costs) in results[0].benchmarks.items():
        lines.append(f"| {name} | {pct(c.cagr)} | {pct(c.total_return)} | "
                     f"{pct(c.max_drawdown)} ({c.dd_peak}..{c.dd_trough}) | - | - | - | ~100% | 0 | "
                     f"${costs:,.0f} |")
    c = results[0].stats.curve
    lines.insert(0, f"Period {c.start} .. {c.end}, start equity ${c.start_equity:,.0f}\n")
    return "\n".join(lines)
