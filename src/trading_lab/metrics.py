"""Backtest metrics and benchmarks (spec 9).

Reporting only: money stays Decimal in the engine; ratios here are floats.
Spec 9 lists what every result must be shown next to: buy-and-hold SPY and
equal-weight buy-and-hold of the 5 symbols, with max drawdown, turnover and
total costs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_FLOOR, Decimal

from .engine import EngineResult
from .models import FeeModel
from .sources import InMemoryPriceSource


@dataclass(frozen=True)
class CurveStats:
    start: date
    end: date
    start_equity: float
    end_equity: float
    total_return: float
    cagr: float
    max_drawdown: float  # as a positive fraction, 0.25 = -25%
    dd_peak: date
    dd_trough: date


def curve_stats(dates: Sequence[date], equity: Sequence[float]) -> CurveStats:
    years = (dates[-1] - dates[0]).days / 365.25
    total = equity[-1] / equity[0] - 1
    cagr = (equity[-1] / equity[0]) ** (1 / years) - 1 if years > 0 else 0.0
    peak, peak_day, worst, worst_peak, worst_trough = equity[0], dates[0], 0.0, dates[0], dates[0]
    for d, e in zip(dates, equity):
        if e > peak:
            peak, peak_day = e, d
        dd = 1 - e / peak
        if dd > worst:
            worst, worst_peak, worst_trough = dd, peak_day, d
    return CurveStats(dates[0], dates[-1], equity[0], equity[-1], total, cagr, worst,
                      worst_peak, worst_trough)


@dataclass(frozen=True)
class Trade:
    symbol: str
    entry_date: date
    exit_date: date
    exit_origin: str  # "signal" or "stop"
    pnl: float  # after both sides' commission and slippage
    ret: float  # pnl / entry cost


@dataclass(frozen=True)
class StrategyStats:
    curve: CurveStats
    trades: list[Trade]
    open_positions: int
    win_rate: float
    avg_win: float
    avg_loss: float
    stop_exits: int
    exposure: float  # average share of equity invested
    turnover: float  # one-way traded notional per year / average equity
    costs: float  # total commission + slippage paid


def closed_trades(res: EngineResult) -> list[Trade]:
    origin = {o.id: o.origin for o in res.orders}
    open_buy: dict[str, object] = {}
    trades = []
    for f in res.fills:
        if f.side == "BUY":
            open_buy[f.symbol] = f
            continue
        b = open_buy.pop(f.symbol)
        cost = float(b.qty * b.fill_price + b.commission)
        proceeds = float(f.qty * f.fill_price - f.commission)
        trades.append(Trade(f.symbol, b.fill_date, f.fill_date, origin[f.order_id],
                            proceeds - cost, proceeds / cost - 1))
    return trades


def strategy_stats(res: EngineResult) -> StrategyStats:
    snaps = res.snapshots
    curve = curve_stats([s.date for s in snaps], [float(s.equity) for s in snaps])
    trades = closed_trades(res)
    wins = [t.ret for t in trades if t.pnl > 0]
    losses = [t.ret for t in trades if t.pnl <= 0]
    years = max((curve.end - curve.start).days / 365.25, 1e-9)
    avg_equity = sum(float(s.equity) for s in snaps) / len(snaps)
    notional = sum(float(f.qty * f.fill_price) for f in res.fills)
    return StrategyStats(
        curve=curve, trades=trades, open_positions=len(res.positions),
        win_rate=len(wins) / len(trades) if trades else 0.0,
        avg_win=sum(wins) / len(wins) if wins else 0.0,
        avg_loss=sum(losses) / len(losses) if losses else 0.0,
        stop_exits=sum(t.exit_origin == "stop" for t in trades),
        exposure=sum(float(s.positions_value / s.equity) for s in snaps) / len(snaps),
        turnover=notional / 2 / years / avg_equity,
        costs=float(sum((f.commission + f.slippage for f in res.fills), Decimal("0"))),
    )


def buy_and_hold(prices: InMemoryPriceSource, symbols: Sequence[str], cash: Decimal,
                 fees: FeeModel = FeeModel()) -> tuple[list[date], list[float], float]:
    """Split `cash` equally, buy whole shares of each symbol at its first open (with
    slippage and commission), hold to the end, mark at each close. Never sold, so
    there is no exit cost. Adjusted prices mean dividends are reinvested.

    The curve starts with `cash` before the first open, so the first day's move
    and the entry costs are part of the return."""
    days = prices.trading_days()
    budget = cash / len(symbols)
    left, holdings, costs = cash, {}, Decimal("0")
    for sym in symbols:
        first = prices.next_bar(sym, date.min)
        price = first.open * (1 + fees.slippage_rate)
        qty = int((budget / (price * (1 + fees.commission_rate))).to_integral_value(ROUND_FLOOR))
        commission = qty * price * fees.commission_rate
        left -= qty * price + commission
        costs += commission + qty * (price - first.open)
        holdings[sym] = qty
    curve = [float(cash)]
    for d in days:
        value = sum((q * prices.last_bar_on_or_before(s, d).close for s, q in holdings.items()),
                    Decimal("0"))
        curve.append(float(left + value))
    return [days[0], *days], curve, float(costs)
