"""Deterministic paper engine (spec sections 5 and 7).

`run()` is a pure function: same alerts + same prices + same config -> same
result, every time. It does no I/O; storage.py persists what it returns.

Timeline for one trading day T, in this order (spec 12, 2026-10-01):
  1. Pending orders fill at T's OPEN (orders were created on an earlier bar's
     close, so this is the "next trading day's open" rule). SELLs before BUYs
     so that exits free up cash and exposure room for entries.
  2. Protective stops are checked for every position still open, including
     one bought at today's open. A pending exit_long has already filled in
     step 1, so a position is never sold twice.
  3. Alerts whose bar closed on T are decided. Accepted ones become pending
     orders for the next bar. Nothing ever fills at the alert bar's close.
     An exit_long after a same-day stop finds no position and is a no-op.
  4. An end-of-day equity snapshot is taken (trading days only).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal

from pydantic import ValidationError

from . import risk
from .models import (
    AlertRecord,
    AppliedAction,
    CorporateAction,
    DecisionRecord,
    EngineConfig,
    EquitySnapshot,
    FillRecord,
    OrderRecord,
    Position,
    Signal,
)
from .sources import PriceSource, RawAlert


@dataclass
class EngineResult:
    alerts: list[AlertRecord] = field(default_factory=list)
    decisions: list[DecisionRecord] = field(default_factory=list)
    orders: list[OrderRecord] = field(default_factory=list)
    fills: list[FillRecord] = field(default_factory=list)
    snapshots: list[EquitySnapshot] = field(default_factory=list)
    applied_actions: list[AppliedAction] = field(default_factory=list)
    cash: Decimal = Decimal("0")
    positions: dict[str, Position] = field(default_factory=dict)


def ingest(raw_alerts: Iterable[RawAlert]) -> list[AlertRecord]:
    """Validate and dedupe alerts. Every alert gets a record, accepted or not.

    Not checked here: the shared secret and staleness. Both are properties of
    live delivery (webhook, wall clock) and belong to the M5 webhook source; a
    replayed historical file is stale by definition.
    """
    records: list[AlertRecord] = []
    seen: set[tuple] = set()
    for i, raw in enumerate(raw_alerts, start=1):
        if raw.fields is None:
            records.append(AlertRecord(id=i, raw_payload=raw.raw_payload, signal=None,
                                       status="rejected", reject_reason="malformed payload"))
            continue
        try:
            sig = Signal.model_validate(raw.fields)
        except ValidationError as e:
            reason = "; ".join(f"{'.'.join(map(str, err['loc'])) or 'payload'}: {err['msg']}"
                               for err in e.errors())
            records.append(AlertRecord(id=i, raw_payload=raw.raw_payload, signal=None,
                                       status="rejected", reject_reason=reason))
            continue
        if sig.dedupe_key in seen:
            records.append(AlertRecord(id=i, raw_payload=raw.raw_payload, signal=sig,
                                       status="duplicate",
                                       reject_reason="duplicate of symbol+bar_time+signal"))
            continue
        seen.add(sig.dedupe_key)
        records.append(AlertRecord(id=i, raw_payload=raw.raw_payload, signal=sig, status="accepted"))
    return records


class _Engine:
    def __init__(self, prices: PriceSource, config: EngineConfig):
        self.prices = prices
        self.cfg = config
        self.res = EngineResult(cash=config.start_cash)
        # Pending BUY order id -> product of split ratios since its signal. The entry
        # signal's ATR is in pre-split price units and must be divided by this.
        self._split_since_signal: dict[int, Decimal] = {}

    # --- valuation (never looks at data from later in the day than "now") -------

    def _mark_at_open(self, symbol: str, day: date) -> Decimal:
        bar = self.prices.bar(symbol, day)
        if bar is not None:
            return bar.open
        prev = self.prices.last_bar_on_or_before(symbol, day)
        if prev is None:
            raise ValueError(f"no price for open position {symbol} on/before {day}")
        return prev.close

    def _exposure_at_open(self, day: date) -> Decimal:
        return sum((p.qty * self._mark_at_open(s, day) for s, p in self.res.positions.items()),
                   Decimal("0"))

    # --- helpers ---------------------------------------------------------------

    def _pending(self, symbol: str | None = None, side: str | None = None) -> list[OrderRecord]:
        return [o for o in self.res.orders if o.status == "pending"
                and (symbol is None or o.symbol == symbol)
                and (side is None or o.side == side)]

    def _snapshot(self, checks: dict[str, tuple[bool, str]]) -> str:
        return json.dumps({"risk": self.cfg.risk.model_dump(mode="json"),
                           "checks": {k: {"allowed": a, "reason": r} for k, (a, r) in checks.items()}},
                          sort_keys=True)

    def _decide(self, alert: AlertRecord, day: date, action: str, accepted: bool,
                reason: str, checks: dict[str, tuple[bool, str]] | None = None) -> DecisionRecord:
        d = DecisionRecord(id=len(self.res.decisions) + 1, alert_id=alert.id, decision_date=day,
                           proposed_action=action, accepted=accepted, reason=reason,
                           rule_snapshot=self._snapshot(checks or {}))
        self.res.decisions.append(d)
        return d

    def _order(self, decision: DecisionRecord, symbol: str, side: str, day: date,
               qty: int | None) -> None:
        self.res.orders.append(OrderRecord(id=len(self.res.orders) + 1, decision_id=decision.id,
                                           symbol=symbol, side=side, created_on=day,
                                           status="pending", qty=qty))

    def _set_order(self, order: OrderRecord, **changes) -> OrderRecord:
        new = order.model_copy(update=changes)
        self.res.orders[order.id - 1] = new
        return new

    # --- step 1: fills at the open ---------------------------------------------

    def fill_pending(self, day: date) -> None:
        due = [o for o in self._pending() if o.created_on < day
               and self.prices.bar(o.symbol, day) is not None]
        buys_today = 0
        for o in sorted(due, key=lambda o: (o.side != "SELL", o.id)):
            if o.side == "SELL":
                self._fill_sell(o, day)
                continue
            # The daily limit is checked again on the fill day: entries delayed by a
            # missing bar must not add up to more than the limit on one day.
            ok, why = risk.check_daily_entries(buys_today, self.cfg.risk.max_new_entries_per_day)
            if not ok:
                self._set_order(o, status="rejected", qty=0, reject_reason=f"daily_entries on fill day: {why}")
                continue
            self._fill_buy(o, day)
            buys_today += self.res.orders[o.id - 1].status == "filled"

    def _fill_buy(self, order: OrderRecord, day: date) -> None:
        r = self.cfg.risk
        fees = self.cfg.instrument(order.symbol).fees
        raw = self.prices.bar(order.symbol, day).open
        price = raw * (1 + fees.slippage_rate)

        exposure = self._exposure_at_open(day)
        equity = self.res.cash + exposure
        qty = min(risk.size_position(equity, exposure, price, r.max_position_pct, r.max_exposure_pct),
                  risk.max_affordable_qty(self.res.cash, price, fees.commission_rate))
        if qty <= 0:
            self._set_order(order, status="rejected", qty=0,
                            reject_reason=f"size rounds to 0 shares at {price} (equity {equity})")
            return

        stop = self._entry_stop(order, price)
        if stop is None:
            self._set_order(order, status="rejected", qty=0,
                            reject_reason=f"ATR stop needs indicator {r.stop_atr_key!r} on the entry signal")
            return

        value = qty * price
        commission = value * fees.commission_rate
        checks = {
            "position_size": risk.check_position_size(value, equity, r.max_position_pct),
            "total_exposure": risk.check_total_exposure(exposure, value, equity, r.max_exposure_pct),
            "cash": risk.check_cash(self.res.cash, value + commission),
        }
        failed = [f"{k}: {why}" for k, (ok, why) in checks.items() if not ok]
        if failed:
            self._set_order(order, status="rejected", qty=qty, reject_reason="; ".join(failed))
            return

        self.res.cash -= value + commission
        self.res.positions[order.symbol] = Position(
            symbol=order.symbol, qty=qty, avg_price=price, stop_price=stop, opened_at=day)
        self._record_fill(self._set_order(order, status="filled", qty=qty), day, raw, price, commission,
                          stop_price=stop)

    def _entry_stop(self, order: OrderRecord, price: Decimal) -> Decimal | None:
        """Protective stop for a BUY filled at `price`; None if the ATR it needs is missing."""
        r = self.cfg.risk
        if r.stop_atr_multiple is None:
            return risk.protective_stop_price(price, r.stop_loss_pct, r.stop_tick)
        # The ATR comes from the entry signal, i.e. from bars up to the signal bar's
        # close. It is known before this fill, so there is no lookahead.
        alert_id = self.res.decisions[order.decision_id - 1].alert_id
        indicators = self.res.alerts[alert_id - 1].signal.indicators or {}
        atr = indicators.get(r.stop_atr_key)
        if atr is None:
            return None
        atr = atr / self._split_since_signal.get(order.id, Decimal("1"))  # into today's price units
        return risk.atr_stop_price(price, atr, r.stop_atr_multiple, r.stop_tick)

    def _fill_sell(self, order: OrderRecord, day: date, raw: Decimal | None = None) -> None:
        """Sell at `raw` (default: today's open). Stop exits pass the stop fill price."""
        pos = self.res.positions.get(order.symbol)
        held = pos.qty if pos else 0
        ok, why = risk.check_long_only(held, order.qty or 0)
        if not ok:
            self._set_order(order, status="rejected", reject_reason=why)
            return
        fees = self.cfg.instrument(order.symbol).fees
        if raw is None:
            raw = self.prices.bar(order.symbol, day).open
        # Same slippage on every sell, stop and gap fills included (spec 12).
        price = raw * (1 - fees.slippage_rate)
        proceeds = order.qty * price
        commission = proceeds * fees.commission_rate
        self.res.cash += proceeds - commission
        if order.qty == held:
            del self.res.positions[order.symbol]
        else:
            self.res.positions[order.symbol] = pos.model_copy(update={"qty": held - order.qty})
        self._record_fill(self._set_order(order, status="filled"), day, raw, price, commission)

    def _record_fill(self, order: OrderRecord, day: date, raw: Decimal, price: Decimal,
                     commission: Decimal, stop_price: Decimal | None = None) -> None:
        self.res.fills.append(FillRecord(
            id=len(self.res.fills) + 1, order_id=order.id, symbol=order.symbol, side=order.side,
            qty=order.qty, fill_date=day, raw_price=raw, fill_price=price, commission=commission,
            slippage=order.qty * abs(price - raw), stop_price=stop_price))

    # --- step 0: corporate actions before the open ------------------------------

    def apply_actions(self, actions: list[CorporateAction]) -> None:
        """Splits and cash dividends on held positions, effective before the open of
        their ex-date. Only meaningful on unadjusted (live) price ledgers."""
        for a in actions:
            if a.kind == "split":
                for o in self._pending(a.symbol, "BUY"):
                    self._split_since_signal[o.id] = self._split_since_signal.get(o.id, Decimal("1")) * a.value
            pos = self.res.positions.get(a.symbol)
            if pos is None:
                continue
            new_pos, cash = _apply_action(pos, a, self.cfg.risk.stop_tick)
            self.res.positions[a.symbol] = new_pos
            self.res.cash += cash
            if a.kind == "split":  # a pending exit must sell the new share count
                for o in self._pending(a.symbol, "SELL"):
                    self._set_order(o, qty=new_pos.qty)
            self.res.applied_actions.append(
                AppliedAction(action=a, qty_before=pos.qty, qty_after=new_pos.qty, cash=cash))

    # --- step 2: protective stops during the day ---------------------------------

    def check_stops(self, day: date) -> None:
        for sym in sorted(self.res.positions):
            pos = self.res.positions[sym]
            bar = self.prices.bar(sym, day)
            if bar is None:
                continue
            raw = risk.stop_fill_price(bar.open, bar.low, pos.stop_price)
            if raw is None:
                continue
            order = OrderRecord(id=len(self.res.orders) + 1, decision_id=None, origin="stop",
                                symbol=sym, side="SELL", created_on=day, status="pending",
                                qty=pos.qty)
            self.res.orders.append(order)
            self._fill_sell(order, day, raw=raw)

    # --- step 4: end-of-day valuation ------------------------------------------

    def snapshot(self, day: date) -> None:
        value = _positions_value(self.res.positions, self.prices, day)
        self.res.snapshots.append(EquitySnapshot(date=day, cash=self.res.cash,
                                                 positions_value=value,
                                                 equity=self.res.cash + value))

    # --- step 3: decisions at the close ----------------------------------------

    def decide(self, alert: AlertRecord, day: date) -> None:
        sig = alert.signal
        sym = sig.symbol
        if sig.signal == "entry_long":
            if sym in self.res.positions or self._pending(sym, "BUY"):
                self._decide(alert, day, "NONE", False, "ignored: position already open or entry pending")
                return
            r = self.cfg.risk
            open_count = len(self.res.positions) + len(self._pending(side="BUY"))
            entries_today = sum(1 for d in self.res.decisions
                                if d.decision_date == day and d.proposed_action == "BUY" and d.accepted)
            checks = {
                "max_open_positions": risk.check_max_open_positions(open_count, r.max_open_positions),
                "daily_entries": risk.check_daily_entries(entries_today, r.max_new_entries_per_day),
            }
            failed = [f"{k}: {why}" for k, (ok, why) in checks.items() if not ok]
            if failed:
                self._decide(alert, day, "BUY", False, "rejected: " + "; ".join(failed), checks)
                return
            d = self._decide(alert, day, "BUY", True, "accepted: fills at next trading day's open", checks)
            self._order(d, sym, "BUY", day, qty=None)  # sized at the fill, from that open
        else:  # exit_long
            pos = self.res.positions.get(sym)
            if pos is None or self._pending(sym, "SELL"):
                self._decide(alert, day, "NONE", False, "ignored: no open position or exit pending")
                return
            d = self._decide(alert, day, "SELL", True,
                             "accepted: sell full position at next trading day's open")
            self._order(d, sym, "SELL", day, qty=pos.qty)


def run(raw_alerts: Iterable[RawAlert], prices: PriceSource, config: EngineConfig | None = None,
        actions: Iterable[CorporateAction] = ()) -> EngineResult:
    eng = _Engine(prices, config or EngineConfig())
    actions_by_day: dict[date, list[CorporateAction]] = {}
    for a in sorted(actions, key=lambda a: (a.date, a.symbol, a.kind)):
        actions_by_day.setdefault(a.date, []).append(a)
    eng.res.alerts = ingest(raw_alerts)

    by_day: dict[date, list[AlertRecord]] = {}
    for a in eng.res.alerts:
        if a.status == "accepted":
            by_day.setdefault(a.signal.bar_time, []).append(a)

    trading_days = set(prices.trading_days())
    for day in sorted(trading_days | set(by_day) | set(actions_by_day)):
        eng.apply_actions(actions_by_day.get(day, []))
        eng.fill_pending(day)
        eng.check_stops(day)
        for alert in by_day.get(day, []):
            eng.decide(alert, day)
        if day in trading_days:
            eng.snapshot(day)
    return eng.res


def _positions_value(positions: dict[str, Position], prices: PriceSource, day: date) -> Decimal:
    total = Decimal("0")
    for sym, pos in positions.items():
        bar = prices.last_bar_on_or_before(sym, day)
        if bar is None:
            raise ValueError(f"no price for open position {sym} on/before {day}")
        total += pos.qty * bar.close
    return total


def equity_from_log(fills: Iterable[FillRecord], prices: PriceSource, day: date,
                    config: EngineConfig | None = None,
                    actions: Iterable[CorporateAction] = ()) -> EquitySnapshot:
    """Recompute end-of-day equity on `day` from the logs and prices alone (spec 9, item 5)."""
    cash, positions = rebuild_from_fills([f for f in fills if f.fill_date <= day], config,
                                         [a for a in actions if a.date <= day])
    value = _positions_value(positions, prices, day)
    return EquitySnapshot(date=day, cash=cash, positions_value=value, equity=cash + value)


def _apply_action(pos: Position, a: CorporateAction, tick: Decimal = risk.CENT
                  ) -> tuple[Position, Decimal]:
    """New position and cash credited for one corporate action on a held position.

    Split: shares x ratio, prices / ratio (stop rounded down to the tick). A
    fractional share left by an odd ratio (e.g. 3:2 on 5 shares) is dropped; a
    broker would pay it as cash in lieu, which is not modelled.
    Dividend: shares x cash per share, shares unchanged.
    """
    if a.kind == "dividend":
        return pos, pos.qty * a.value
    qty = int((pos.qty * a.value).to_integral_value(rounding=ROUND_FLOOR))
    return pos.model_copy(update={
        "qty": qty, "avg_price": pos.avg_price / a.value,
        "stop_price": (pos.stop_price / a.value).quantize(tick, rounding=ROUND_FLOOR),
    }), Decimal("0")


def rebuild_from_fills(fills: Iterable[FillRecord], config: EngineConfig | None = None,
                       actions: Iterable[CorporateAction] = ()) -> tuple[Decimal, dict[str, Position]]:
    """Recompute cash and positions from the fill log (and the corporate-action log,
    for live ledgers) alone (spec 7: replay reproduces state).

    Actions take effect before the open of their date, so they come before that
    day's fills."""
    cfg = config or EngineConfig()
    cash = cfg.start_cash
    positions: dict[str, Position] = {}
    events = [((a.date, 0, 0), a) for a in actions] + [((f.fill_date, 1, f.id), f) for f in fills]
    for _, e in sorted(events, key=lambda x: x[0]):
        if isinstance(e, CorporateAction):
            if e.symbol in positions:
                positions[e.symbol], credit = _apply_action(positions[e.symbol], e, cfg.risk.stop_tick)
                cash += credit
        elif e.side == "BUY":
            cash -= e.qty * e.fill_price + e.commission
            positions[e.symbol] = Position(
                symbol=e.symbol, qty=e.qty, avg_price=e.fill_price, stop_price=e.stop_price,
                opened_at=e.fill_date)
        else:
            cash += e.qty * e.fill_price - e.commission
            pos = positions[e.symbol]
            if e.qty == pos.qty:
                del positions[e.symbol]
            else:
                positions[e.symbol] = pos.model_copy(update={"qty": pos.qty - e.qty})
    return cash, positions
