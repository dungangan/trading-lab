"""Opening range breakout (ORB), long only, on 5-minute bars (spec 12, 2026-10-02).

From the owner's notes (Strateji 2, ORB; "oyundaki hisseler" filters), made
mechanical. Every number below is a decision in the spec's log.

Per symbol and session:
  Candidate (known at 09:35, after the first bar):
    - gap: |first open / previous daily close - 1| >= 2%
    - "high volume": first-bar volume >= its average over the previous 10
      sessions (owner's choice 2026-10-02; 2x left 3 trades in 42 sessions)
    - rising volatility: daily ATR(14) at yesterday's close > its 20-day average
    - opening range (first 5-minute bar, high - low) < 0.5 x ATR(14): "clearly
      below ATR"
  Entry: the first bar STARTING between 09:35 and 11:30 (so closing by 11:35)
    that CLOSES above the opening range high; buy at the NEXT bar's open (never
    at the signal bar's close).
  Stop: opening range low. Target: entry + 2 x (entry - stop).
  Exits, checked on every bar from the entry bar on, in this order:
    - bar opens at/below the stop -> sell at the open; at/above the target -> sell
      at the open (the open comes first, so the order is known)
    - otherwise low <= stop -> sell at the stop; high >= target -> at the target
      (stop checked first: when both lie inside one bar, the order is unknown
      and the worse outcome is assumed)
    - close: still open at 16:00 -> sell at the last bar's close. Never overnight.
      Only symbols whose data runs to the session's close trade at all.
  Size: risk 1% of start-of-day equity: qty = 1% equity / (entry - stop),
    capped by the section 6 limits on CURRENT equity (20% per position, 80%
    total, 4 positions, 3 new entries a day), whole shares, cash never negative.
  Costs: 0.05% slippage and 0.05% commission per side, like the daily engine.

The session is simulated bar by bar after the close (an end-of-day replay).
Every decision at bar t reads bars up to t only; tests check that removing
the bars after t changes nothing before t. The result equals what a live
5-minute poller would have done, without the computer being on all evening.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_FLOOR, Decimal

from . import risk
from .models import Bar, FeeModel, RiskConfig
from .indicators import atr, sma

ENTRY_FROM, ENTRY_UNTIL = time(9, 35), time(11, 30)  # signal bars STARTING in this window
EARLIEST_CLOSE_BAR = time(12, 55)  # last bar of a 13:00 early-close session


@dataclass(frozen=True)
class IBar:
    """One 5-minute bar; `ts` is the bar's START, America/New_York."""

    symbol: str
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class OrbConfig:
    min_gap: Decimal = Decimal("0.02")
    min_rel_volume: Decimal = Decimal("1")
    rel_volume_sessions: int = 10
    max_range_atr: Decimal = Decimal("0.5")
    risk_pct: Decimal = Decimal("0.01")
    target_r: Decimal = Decimal("2")
    # The section 6 limits, from the same config class and checked by the same
    # functions in risk.py as the daily portfolios. Only the stop fields of
    # RiskConfig are unused here: the ORB stop is the opening range low.
    limits: RiskConfig = RiskConfig()
    fees: FeeModel = FeeModel()


@dataclass(frozen=True)
class DayContext:
    """What is known about a symbol before the session opens."""

    prev_close: Decimal
    atr14: Decimal
    atr14_avg20: Decimal
    first_bar_volume_avg: Decimal | None  # None: not enough history yet


@dataclass(frozen=True)
class OrbTrade:
    symbol: str
    day: date
    entry_ts: datetime
    entry_raw: Decimal
    entry_price: Decimal
    qty: int
    stop: Decimal
    target: Decimal
    exit_ts: datetime
    exit_raw: Decimal
    exit_price: Decimal
    exit_reason: str  # stop | target | close
    commission: Decimal
    slippage: Decimal
    pnl: Decimal


@dataclass(frozen=True)
class OrbNote:
    """A candidate that did not trade, with the reason (for the daily report)."""

    symbol: str
    day: date
    reason: str


@dataclass
class OrbDay:
    day: date
    start_equity: Decimal
    end_equity: Decimal
    trades: list[OrbTrade] = field(default_factory=list)
    notes: list[OrbNote] = field(default_factory=list)


def contexts(daily: Sequence[Bar], first_bar_volumes: dict[date, int], sessions: Sequence[date],
             cfg: OrbConfig = OrbConfig()) -> dict[date, DayContext]:
    """Pre-open context for each session from daily bars strictly BEFORE it and the
    first-bar volumes of earlier sessions only."""
    a14 = atr(daily, 14)
    a14_avg = sma([x if x is not None else Decimal("0") for x in a14], 20)
    out = {}
    for day in sessions:
        i = max((k for k, b in enumerate(daily) if b.date < day), default=None)
        if i is None or a14[i] is None or a14_avg[i] is None or i < 14 + 20:
            continue
        prior = sorted(d for d in first_bar_volumes if d < day)[-cfg.rel_volume_sessions:]
        avg = (Decimal(sum(first_bar_volumes[d] for d in prior)) / len(prior)
               if len(prior) == cfg.rel_volume_sessions else None)
        out[day] = DayContext(daily[i].close, a14[i], a14_avg[i], avg)
    return out


def _floor(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_FLOOR))


def simulate_day(day: date, bars: dict[str, list[IBar]], ctx: dict[str, DayContext],
                 equity: Decimal, cfg: OrbConfig = OrbConfig(), require_complete: bool = True) -> OrbDay:
    """One session, bar by bar, for all symbols. Starts and ends flat.

    Data gate (require_complete): a symbol only trades if its bars run to the
    session's last bar, and that last bar is at 12:55 or later (a full or an
    early-close session). Otherwise "flat by the close" would sell at whatever
    bar the download happened to end on, a price that was not the close. This
    reads the whole session, so it is a data-quality filter applied before the
    replay, not a trading decision; the no-lookahead test turns it off."""
    fees, lim = cfg.fees, cfg.limits
    result = OrbDay(day, equity, equity)
    cash = equity
    ends = [v[-1].ts for v in bars.values() if v]
    session_end = max(ends) if ends else None
    # --- candidates after the first bar -----------------------------------------
    setups: dict[str, tuple[Decimal, Decimal]] = {}  # symbol -> (range high, range low)
    for sym in sorted(bars):
        b0 = bars[sym][0] if bars[sym] else None
        c = ctx.get(sym)
        if b0 is None or b0.ts.time() != time(9, 30) or c is None:
            continue
        gap = b0.open / c.prev_close - 1
        if abs(gap) < cfg.min_gap:
            continue  # not "in play": no note, most symbols on most days
        why = None
        if require_complete and (session_end.time() < EARLIEST_CLOSE_BAR or bars[sym][-1].ts != session_end):
            why = f"incomplete session data (last bar {bars[sym][-1].ts:%H:%M})"
        elif c.first_bar_volume_avg is None:
            why = "not enough volume history"
        elif b0.volume < cfg.min_rel_volume * c.first_bar_volume_avg:
            why = f"first-bar volume {b0.volume} < {cfg.min_rel_volume} x avg {c.first_bar_volume_avg:.0f}"
        elif c.atr14 <= c.atr14_avg20:
            why = f"ATR14 {c.atr14:.2f} not above its 20-day average {c.atr14_avg20:.2f}"
        elif b0.high - b0.low >= cfg.max_range_atr * c.atr14:
            why = f"opening range {b0.high - b0.low:.2f} >= {cfg.max_range_atr} x ATR14 {c.atr14:.2f}"
        if why:
            result.notes.append(OrbNote(sym, day, f"gap {gap:+.1%}: {why}"))
        else:
            setups[sym] = (b0.high, b0.low)

    # --- walk the session in time order -------------------------------------------
    times = sorted({b.ts for sym in setups for b in bars[sym]})
    by_ts = {sym: {b.ts: b for b in bars[sym]} for sym in setups}
    pending: dict[str, IBar] = {}  # symbol -> signal bar; buy at the next bar's open
    open_pos: dict[str, dict] = {}
    done: set[str] = set()
    entries = 0
    last_close: dict[str, IBar] = {}

    def sell(sym: str, b: IBar, raw: Decimal, reason: str) -> None:
        nonlocal cash
        p = open_pos.pop(sym)
        price = raw * (1 - fees.slippage_rate)
        proceeds = p["qty"] * price
        commission = proceeds * fees.commission_rate
        cash += proceeds - commission
        cost = p["qty"] * p["price"] + p["commission"]
        result.trades.append(OrbTrade(
            sym, day, p["ts"], p["raw"], p["price"], p["qty"], p["stop"], p["target"], b.ts, raw, price,
            reason, p["commission"] + commission,
            p["qty"] * (p["price"] - p["raw"]) + p["qty"] * (raw - price), proceeds - commission - cost))
        done.add(sym)

    for ts in times:
        # 1. fills at this bar's open for signals from the previous bar
        for sym in sorted(pending):
            b = by_ts[sym].get(ts)
            if b is None:
                continue
            pending.pop(sym)
            hi, lo = setups[sym]
            raw = b.open
            price = raw * (1 + fees.slippage_rate)
            note = None
            positions_ok, positions_why = risk.check_max_open_positions(len(open_pos), lim.max_open_positions)
            entries_ok, entries_why = risk.check_daily_entries(entries, lim.max_new_entries_per_day)
            if raw <= lo:
                note = "next open at or below the opening range low"
            elif not positions_ok:
                note = positions_why
            elif not entries_ok:
                note = entries_why
            else:
                exposure = sum((p["qty"] * by_ts[s][ts].open if ts in by_ts[s] else p["qty"] * p["raw"]
                                for s, p in open_pos.items()), Decimal("0"))
                # Risk budget: 1% of START-of-day equity (spec 12). Section 6 caps:
                # CURRENT equity, marked at this open, like the daily engine.
                risk_qty = _floor(cfg.risk_pct * equity / (price - lo))
                cap_qty = risk.size_position(cash + exposure, exposure, price,
                                             lim.max_position_pct, lim.max_exposure_pct)
                cash_qty = risk.max_affordable_qty(cash, price, fees.commission_rate)
                qty = min(risk_qty, cap_qty, cash_qty)
                if qty <= 0:
                    note = "size rounds to 0 shares"
                else:
                    commission = qty * price * fees.commission_rate
                    cash -= qty * price + commission
                    entries += 1
                    open_pos[sym] = {"ts": ts, "raw": raw, "price": price, "qty": qty, "stop": lo,
                                     "target": price + cfg.target_r * (price - lo), "commission": commission}
            if note:
                result.notes.append(OrbNote(sym, day, f"breakout not taken: {note}"))
                done.add(sym)
        # 2. exits on this bar (including the bar just entered)
        for sym in sorted(open_pos):
            b = by_ts[sym].get(ts)
            if b is None:
                continue
            p = open_pos[sym]
            # The open is the bar's first price, so a gap through either level is
            # known to come first. Only when both are touched INSIDE the bar is the
            # order unknown; then the stop (the worse outcome) is assumed.
            if b.open <= p["stop"]:
                sell(sym, b, b.open, "stop")
            elif b.open >= p["target"]:
                sell(sym, b, b.open, "target")
            elif b.low <= p["stop"]:
                sell(sym, b, p["stop"], "stop")
            elif b.high >= p["target"]:
                sell(sym, b, p["target"], "target")
        # 3. signals on this bar's close -> pending for the next bar
        for sym in sorted(setups):
            b = by_ts[sym].get(ts)
            if b is None:
                continue
            last_close[sym] = b
            if sym in done or sym in open_pos or sym in pending:
                continue
            if ENTRY_FROM <= ts.time() <= ENTRY_UNTIL and b.close > setups[sym][0]:
                pending[sym] = b
    # 4. flat by the close
    for sym in sorted(open_pos):
        b = last_close[sym]
        sell(sym, b, b.close, "close")
    for sym in sorted(set(setups) - done - set(pending)):
        result.notes.append(OrbNote(sym, day, "no close above the opening range by 11:30"))
    result.end_equity = cash
    return result


def run_orb(days: Sequence[date], bars_by_day: dict[date, dict[str, list[IBar]]],
            ctx_by_day: dict[date, dict[str, DayContext]], start_equity: Decimal = Decimal("10000"),
            cfg: OrbConfig = OrbConfig()) -> list[OrbDay]:
    """Chain sessions: each day starts with the previous day's ending equity."""
    out, equity = [], start_equity
    for d in sorted(days):
        r = simulate_day(d, bars_by_day.get(d, {}), ctx_by_day.get(d, {}), equity, cfg)
        out.append(r)
        equity = r.end_equity
    return out
