"""Alert schema and the types shared by the risk engine, brokers and worker."""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)


class Action(StrEnum):
    BUY = "buy"
    SELL = "sell"
    CLOSE = "close"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class AlertStatus(StrEnum):
    """Life cycle of a stored alert."""

    PENDING = "pending"
    PROCESSING = "processing"
    EXECUTED = "executed"
    REJECTED = "rejected"
    SKIPPED = "skipped"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"


class OrderStatus(StrEnum):
    """Outcome of an order. UNKNOWN means it may or may not have been executed."""

    SENDING = "sending"
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


def _parse_iso_timestamp(value: Any) -> datetime:
    """Accept only ISO 8601 strings with a UTC offset; bare numbers are ambiguous."""
    if not isinstance(value, str):
        raise ValueError("must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("must be ISO 8601, for example 2026-01-31T12:00:00Z") from None
    if parsed.tzinfo is None:
        raise ValueError("must include a time zone, for example a trailing Z")
    return parsed.astimezone(UTC)


Timestamp = Annotated[datetime, BeforeValidator(_parse_iso_timestamp)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
# Alert numbers come from outside, so their size is limited as well.
AlertNumber = Annotated[Decimal, Field(gt=0, max_digits=20, allow_inf_nan=False)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class Alert(BaseModel):
    """The JSON body sent by TradingView. Unknown fields are refused so typos are noticed."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    secret: SecretStr
    alert_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    timestamp: Timestamp
    symbol: ShortText
    action: Action
    strategy: ShortText
    stop_loss: AlertNumber | None = None
    take_profit: AlertNumber | None = None
    risk_percent: AlertNumber | None = None
    price: AlertNumber | None = None

    @field_validator("symbol")
    @classmethod
    def _uppercase(cls, value: str) -> str:
        return value.upper()


class StoredAlert(BaseModel):
    """An accepted alert as saved in the database. It never contains the secret."""

    model_config = ConfigDict(frozen=True)

    id: int
    alert_id: str
    received_at: datetime
    alert_time: datetime
    symbol: str
    action: Action
    strategy: str
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    risk_percent: Decimal | None = None
    price: Decimal | None = None
    status: AlertStatus
    reason: str | None = None


class AccountInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    account_id: str
    balance: Decimal
    equity: Decimal
    currency: str
    is_demo: bool
    hedging: bool


class SymbolInfo(BaseModel):
    """Contract details. Prices are absent until the broker has a quote."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = ""
    tick_size: PositiveDecimal
    # Value in account currency of a one-tick move for one lot.
    tick_value: PositiveDecimal
    volume_min: PositiveDecimal
    volume_max: PositiveDecimal
    volume_step: PositiveDecimal
    # Minimum distance between the current price and a stop, as a price difference.
    min_stop_distance: Annotated[Decimal, Field(ge=0)] = Decimal(0)
    spread: Annotated[Decimal, Field(ge=0)] = Decimal(0)
    can_buy: bool = True
    can_sell: bool = True
    bid: PositiveDecimal | None = None
    ask: PositiveDecimal | None = None


class Position(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticket: int
    symbol: str
    side: Side
    volume: Decimal
    price_open: Decimal
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    profit: Decimal = Decimal(0)
    # True only when this application opened the position.
    managed: bool = True


class OrderRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    side: Side
    volume: PositiveDecimal
    stop_loss: PositiveDecimal
    take_profit: PositiveDecimal | None = None
    comment: str = ""


class OrderResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: OrderStatus
    message: str
    ticket: int | None = None
    volume: Decimal | None = None
    price: Decimal | None = None
    retcode: int | None = None
