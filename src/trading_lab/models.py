"""Domain models.

Money and prices are `Decimal` everywhere so that a replay reproduces the
portfolio bit-for-bit (no float drift between runs or platforms).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SignalType = Literal["entry_long", "exit_long"]
Side = Literal["BUY", "SELL"]

# v0 is daily bars only (spec section 3). TradingView sends "D" or "1D".
DAILY_TIMEFRAMES = {"D", "1D"}


class Signal(BaseModel):
    """Normalized signal (spec section 4). Strict: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(min_length=1)
    timeframe: str
    bar_time: date
    close: Decimal = Field(gt=0)
    signal: SignalType
    rule: str = Field(min_length=1)
    indicators: dict[str, Decimal] | None = None
    # Only meaningful for the M5 webhook; carried but never checked in M1.
    secret: str | None = Field(default=None, exclude=True, repr=False)

    @field_validator("bar_time", mode="before")
    @classmethod
    def _parse_bar_time(cls, v: object) -> object:
        # Accept "2026-09-30" as well as TradingView style "2026-09-30T00:00:00Z".
        if isinstance(v, str) and "T" in v:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).date()
        return v

    @field_validator("timeframe")
    @classmethod
    def _daily_only(cls, v: str) -> str:
        if v not in DAILY_TIMEFRAMES:
            raise ValueError(f"only daily timeframe is supported in v0, got {v!r}")
        return v

    @property
    def dedupe_key(self) -> tuple[str, date, str]:
        return (self.symbol, self.bar_time, self.signal)


class Bar(BaseModel):
    """One daily OHLC bar. Prices are split/dividend adjusted (see sources.py)."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    date: date
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def _consistent(self) -> Bar:
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError(f"inconsistent OHLC for {self.symbol} {self.date}")
        return self


class FeeModel(BaseModel):
    """Per-side costs as fractions of notional (0.0005 = 0.05%)."""

    model_config = ConfigDict(frozen=True)

    commission_rate: Decimal = Decimal("0.0005")
    slippage_rate: Decimal = Decimal("0.0005")


class Instrument(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    currency: str = "USD"
    lot_size: int = 1
    fees: FeeModel = FeeModel()


class RiskConfig(BaseModel):
    """Spec section 6 values (DECIDED)."""

    model_config = ConfigDict(frozen=True)

    max_position_pct: Decimal = Decimal("0.20")
    max_exposure_pct: Decimal = Decimal("0.80")
    max_open_positions: int = 4
    max_new_entries_per_day: int = 3
    stop_loss_pct: Decimal = Decimal("0.08")
    # Stops are placed on this price grid, rounded down. One cent is the real US
    # tick; backtests on split-adjusted history use a finer grid because a cent
    # is a large step on a $0.40 adjusted price (spec 12, M3).
    stop_tick: Decimal = Decimal("0.01")
    # When set, the stop is `fill - stop_atr_multiple * indicators[stop_atr_key]`
    # from the entry signal instead of `stop_loss_pct` below the fill.
    stop_atr_multiple: Decimal | None = None
    stop_atr_key: str = "atr10"


class EngineConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    start_cash: Decimal = Decimal("10000")
    currency: str = "USD"
    risk: RiskConfig = RiskConfig()
    default_fees: FeeModel = FeeModel()
    instruments: dict[str, Instrument] = Field(default_factory=dict)

    def instrument(self, symbol: str) -> Instrument:
        return self.instruments.get(symbol) or Instrument(symbol=symbol, fees=self.default_fees)


# --- ledger records (what the engine emits and storage persists) ---------------


class AlertRecord(BaseModel):
    id: int
    raw_payload: str
    signal: Signal | None
    status: Literal["accepted", "rejected", "duplicate"]
    reject_reason: str | None = None


class DecisionRecord(BaseModel):
    id: int
    alert_id: int
    decision_date: date
    proposed_action: Literal["BUY", "SELL", "NONE"]
    accepted: bool
    reason: str
    rule_snapshot: str


class OrderRecord(BaseModel):
    id: int
    decision_id: int | None  # None for protective-stop exits, which no alert decided
    origin: Literal["signal", "stop"] = "signal"
    symbol: str
    side: Side
    created_on: date
    status: Literal["pending", "filled", "rejected"]
    qty: int | None = None  # BUY qty is only known at fill time (sized at next open)
    reject_reason: str | None = None


class FillRecord(BaseModel):
    id: int
    order_id: int
    symbol: str
    side: Side
    qty: int
    fill_date: date
    raw_price: Decimal  # the bar's open before slippage
    fill_price: Decimal  # effective price after slippage
    commission: Decimal
    slippage: Decimal  # slippage cost in currency (qty * |fill_price - raw_price|)
    stop_price: Decimal | None = None  # BUY only: the protective stop set at entry


class CorporateAction(BaseModel):
    """A split or cash dividend effective at the start of `date` (the ex-date).

    Only used with UNADJUSTED price ledgers (live paper trading). Backtests run
    on split/dividend-adjusted prices, where these are already in the prices.
    """

    model_config = ConfigDict(frozen=True)

    symbol: str
    date: date
    kind: Literal["split", "dividend"]
    value: Decimal = Field(gt=0)  # split: new shares per old share; dividend: cash per share


class AppliedAction(BaseModel):
    """Audit record of a corporate action applied to a held position."""

    action: CorporateAction
    qty_before: int
    qty_after: int
    cash: Decimal  # dividend cash credited (0 for splits)


class EquitySnapshot(BaseModel):
    """End-of-day valuation: open positions marked at their last close on or before `date`."""

    date: date
    cash: Decimal
    positions_value: Decimal
    equity: Decimal


class Position(BaseModel):
    symbol: str
    qty: int
    avg_price: Decimal  # effective fill price incl. slippage, excl. commission
    stop_price: Decimal
    opened_at: date
