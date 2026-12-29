"""Core data models for opalbot.

All timestamps are UTC epoch milliseconds (int).
All prices, quantities, and money values use Decimal to avoid float rounding errors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any


class TradingMode(str, Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    TESTNET = "TESTNET"
    LIVE = "LIVE"


class DirectionMode(str, Enum):
    BOTH = "BOTH"
    LONG_ONLY = "LONG_ONLY"
    SHORT_ONLY = "SHORT_ONLY"

    def allows_long(self) -> bool:
        return self in (DirectionMode.BOTH, DirectionMode.LONG_ONLY)

    def allows_short(self) -> bool:
        return self in (DirectionMode.BOTH, DirectionMode.SHORT_ONLY)


class SignalAction(str, Enum):
    ENTER_LONG = "ENTER_LONG"
    ENTER_SHORT = "ENTER_SHORT"
    EXIT = "EXIT"
    UPDATE_SL = "UPDATE_SL"
    HOLD = "HOLD"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class PositionSide(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"


class OrderRole(str, Enum):
    ENTRY = "ENTRY"
    SL = "SL"
    EXIT = "EXIT"


class OrderStatus(str, Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELING = "CANCELING"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"
    ERROR = "ERROR"


class HaltPositionAction(str, Enum):
    KEEP_SL_AND_HALT = "KEEP_SL_AND_HALT"
    FLATTEN_ALL = "FLATTEN_ALL"


class TriggerSource(str, Enum):
    MARK_PRICE = "MARK_PRICE"
    LAST_PRICE = "LAST_PRICE"


@dataclass(frozen=True)
class SymbolRule:
    symbol: str
    status: str
    contract_type: str
    base_asset: str
    quote_asset: str
    step_size: Decimal
    tick_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_leverage: Decimal = Decimal("5")
    onboard_date: int | None = None


@dataclass(frozen=True)
class Bar:
    symbol: str
    interval: str  # "1h" | "4h"
    open_time: int
    close_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    is_closed: bool = True


@dataclass(frozen=True)
class FundingEvent:
    symbol: str
    funding_time: int
    funding_rate: Decimal


@dataclass(frozen=True)
class Signal:
    symbol: str
    bar_close_time: int
    action: SignalAction
    ref_price: Decimal
    atr: Decimal
    proposed_sl: Decimal | None = None
    reason: str = ""


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    quantity: Decimal = Decimal("0")
    notional: Decimal = Decimal("0")
    leverage: Decimal = Decimal("0")
    estimated_risk: Decimal = Decimal("0")
    reject_reason: str | None = None


@dataclass(frozen=True)
class OrderIntent:
    client_order_id: str
    symbol: str
    role: OrderRole
    side: OrderSide
    order_type: str  # "LIMIT" | "MARKET" | "STOP_MARKET"
    quantity: Decimal
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    post_only: bool = False
    timeout_sec: int = 120
    max_slippage_bps: int = 12
    trigger_source: TriggerSource = TriggerSource.MARK_PRICE


@dataclass
class OrderRecord:
    client_order_id: str
    symbol: str
    role: OrderRole
    side: OrderSide
    order_type: str
    status: OrderStatus
    req_qty: Decimal
    filled_qty: Decimal = Decimal("0")
    avg_price: Decimal = Decimal("0")
    stop_price: Decimal | None = None
    exchange_order_id: str | None = None
    raw_json: dict[str, Any] = field(default_factory=dict)
    created_at: int = 0
    updated_at: int = 0


@dataclass
class Position:
    symbol: str
    side: PositionSide = PositionSide.FLAT
    quantity: Decimal = Decimal("0")
    entry_price: Decimal = Decimal("0")
    mark_price: Decimal = Decimal("0")
    unrealized_pnl: Decimal = Decimal("0")
    liquidation_price: Decimal | None = None
    stop_order_id: str | None = None
    stop_price: Decimal | None = None
    highest_close: Decimal | None = None
    lowest_close: Decimal | None = None
    entry_time: int | None = None
    updated_at: int = 0

    @property
    def is_open(self) -> bool:
        return self.side != PositionSide.FLAT and self.quantity > 0

    @property
    def notional(self) -> Decimal:
        px = self.mark_price if self.mark_price > 0 else self.entry_price
        return self.quantity * px

    def open_risk(self) -> Decimal:
        if not self.is_open or self.stop_price is None:
            return Decimal("0")
        return abs(self.entry_price - self.stop_price) * self.quantity


@dataclass
class AccountState:
    equity: Decimal
    available_balance: Decimal
    used_margin: Decimal
    peak_equity: Decimal
    day_start_equity: Decimal
    day_start_date_utc: str
    halted: bool = False
    halt_reason: str | None = None
    halt_time: int | None = None
    paused: bool = False
    direction_mode: DirectionMode = DirectionMode.BOTH

    @property
    def drawdown(self) -> Decimal:
        if self.peak_equity <= 0:
            return Decimal("0")
        dd = (self.peak_equity - self.equity) / self.peak_equity
        return dd if dd > 0 else Decimal("0")

    @property
    def daily_loss_ratio(self) -> Decimal:
        if self.day_start_equity <= 0:
            return Decimal("0")
        loss = (self.day_start_equity - self.equity) / self.day_start_equity
        return loss if loss > 0 else Decimal("0")


@dataclass(frozen=True)
class TradeRecord:
    symbol: str
    side: PositionSide
    entry_time: int
    exit_time: int
    entry_price: Decimal
    exit_price: Decimal
    quantity: Decimal
    gross_pnl: Decimal
    fees: Decimal
    funding_pnl: Decimal
    net_pnl: Decimal
    exit_reason: str
