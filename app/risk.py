"""Risk engine: pure functions that decide whether a trade is allowed and how large it is.

This module does no I/O and knows nothing about webhooks, brokers or the database. Every
input is passed in, so each rule can be tested on its own. Anything missing or unexpected
leads to a rejection, never to an approval.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from app.models import AccountInfo, Position, Side, SymbolInfo

logger = logging.getLogger(__name__)

HUNDRED = Decimal(100)


@dataclass(frozen=True)
class RiskLimits:
    default_risk_percent: Decimal
    max_risk_percent: Decimal
    max_daily_loss_percent: Decimal
    max_drawdown_percent: Decimal
    max_open_trades: int
    max_trades_per_symbol: int


@dataclass(frozen=True)
class EquityState:
    """Reference points for the loss limits. `day` is the date in the reset time zone."""

    day: date
    day_start_equity: Decimal
    peak_equity: Decimal


@dataclass(frozen=True)
class EntryRequest:
    side: Side
    stop_loss: Decimal | None
    take_profit: Decimal | None = None
    risk_percent: Decimal | None = None


@dataclass(frozen=True)
class Decision:
    approved: bool
    reason: str
    volume: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    details: dict[str, str] = field(default_factory=dict)


class _RejectedError(Exception):
    """Raised by a check to stop the evaluation with a reason."""


def roll_equity(
    previous: EquityState | None, equity: Decimal, now: datetime, zone: ZoneInfo
) -> EquityState:
    """Update the reference points, starting a new day at midnight in `zone`."""
    today = now.astimezone(zone).date()
    if previous is None:
        return EquityState(today, equity, equity)
    day_start = previous.day_start_equity if previous.day == today else equity
    return EquityState(today, day_start, max(previous.peak_equity, equity))


def calculate_volume(
    equity: Decimal, risk_percent: Decimal, stop_distance: Decimal, symbol: SymbolInfo
) -> Decimal:
    """Lots that lose at most `risk_percent` of equity at the stop, rounded DOWN to the step.

    The result can be below the minimum lot, including zero. The caller must reject it then.
    """
    loss_per_lot = stop_distance / symbol.tick_size * symbol.tick_value
    risk_amount = equity * risk_percent / HUNDRED
    raw = min(risk_amount / loss_per_lot, symbol.volume_max)
    steps = (raw / symbol.volume_step).to_integral_value(rounding=ROUND_DOWN)
    return steps * symbol.volume_step


def evaluate_entry(
    request: EntryRequest,
    *,
    account: AccountInfo | None,
    symbol: SymbolInfo | None,
    positions: Sequence[Position] | None,
    equity_state: EquityState | None,
    limits: RiskLimits,
    kill_switch: bool | None,
) -> Decision:
    """Run every check for a new trade. Close alerts do not go through this function."""
    try:
        if kill_switch is None:
            raise _RejectedError("kill switch state is unavailable")
        if kill_switch:
            raise _RejectedError("kill switch is on")
        if account is None:
            raise _RejectedError("account information is unavailable")
        if symbol is None:
            raise _RejectedError("symbol information is unavailable")
        if positions is None:
            raise _RejectedError("open positions are unavailable")
        if equity_state is None:
            raise _RejectedError("equity history is unavailable")

        _check_loss_limits(account, equity_state, limits)
        _check_trade_counts(account, symbol, positions, limits)
        return _size_trade(request, account, symbol, limits)
    except _RejectedError as rejected:
        return Decision(approved=False, reason=str(rejected))
    except Exception as exc:
        logger.exception("Risk check failed with an error")
        return Decision(approved=False, reason=f"risk check error: {type(exc).__name__}")


def _check_loss_limits(account: AccountInfo, state: EquityState, limits: RiskLimits) -> None:
    if account.equity <= 0:
        raise _RejectedError("account equity is not positive")
    if state.day_start_equity <= 0 or state.peak_equity <= 0:
        raise _RejectedError("equity history is invalid")

    # Equity already contains open profit and loss, so floating losses count.
    daily_loss = (state.day_start_equity - account.equity) / state.day_start_equity * HUNDRED
    if daily_loss >= limits.max_daily_loss_percent:
        raise _RejectedError(
            f"daily loss limit reached: {daily_loss:.2f}% of {limits.max_daily_loss_percent}%"
        )
    drawdown = (state.peak_equity - account.equity) / state.peak_equity * HUNDRED
    if drawdown >= limits.max_drawdown_percent:
        raise _RejectedError(
            f"drawdown limit reached: {drawdown:.2f}% of {limits.max_drawdown_percent}%"
        )


def _check_trade_counts(
    account: AccountInfo, symbol: SymbolInfo, positions: Sequence[Position], limits: RiskLimits
) -> None:
    managed = [p for p in positions if p.managed]
    if len(managed) >= limits.max_open_trades:
        raise _RejectedError(f"maximum open trades reached: {limits.max_open_trades}")
    on_symbol = sum(p.symbol == symbol.name for p in managed)
    if on_symbol >= limits.max_trades_per_symbol:
        raise _RejectedError(
            f"maximum trades for {symbol.name} reached: {limits.max_trades_per_symbol}"
        )
    # A netting account merges a new order into the existing position, whoever opened it.
    if not account.hedging and any(p.symbol == symbol.name for p in positions):
        raise _RejectedError(f"netting account already has a position on {symbol.name}")


def _size_trade(
    request: EntryRequest, account: AccountInfo, symbol: SymbolInfo, limits: RiskLimits
) -> Decision:
    if symbol.bid is None or symbol.ask is None:
        raise _RejectedError(f"no current price for {symbol.name}")
    if symbol.ask < symbol.bid:
        raise _RejectedError(f"invalid quote for {symbol.name}: ask is below bid")
    if request.stop_loss is None:
        raise _RejectedError("stop loss is missing")

    buying = request.side is Side.BUY
    if not (symbol.can_buy if buying else symbol.can_sell):
        raise _RejectedError(f"{request.side} trades are not allowed on {symbol.name}")

    # A trade opens at one side of the quote and its stop is triggered at the other side.
    entry, exit_price = (symbol.ask, symbol.bid) if buying else (symbol.bid, symbol.ask)
    direction = 1 if buying else -1
    stop_loss = _to_tick(request.stop_loss, symbol.tick_size)
    stop_gap = (exit_price - stop_loss) * direction
    if stop_loss <= 0 or stop_gap <= 0:
        side_word = "below" if buying else "above"
        raise _RejectedError(f"stop loss {stop_loss} must be {side_word} the price {exit_price}")
    if stop_gap < symbol.min_stop_distance:
        raise _RejectedError(
            f"stop loss is too close: {stop_gap} is under the minimum {symbol.min_stop_distance}"
        )

    take_profit = None
    if request.take_profit is not None:
        take_profit = _to_tick(request.take_profit, symbol.tick_size)
        target_gap = (take_profit - entry) * direction
        if target_gap <= 0:
            side_word = "above" if buying else "below"
            raise _RejectedError(f"take profit {take_profit} must be {side_word} the price {entry}")
        if target_gap < symbol.min_stop_distance:
            raise _RejectedError(
                f"take profit is too close: {target_gap} is under the minimum "
                f"{symbol.min_stop_distance}"
            )

    requested = (
        request.risk_percent if request.risk_percent is not None else limits.default_risk_percent
    )
    if requested <= 0:
        raise _RejectedError("risk percent must be positive")
    risk_percent = min(requested, limits.max_risk_percent)

    distance = (entry - stop_loss) * direction
    volume = calculate_volume(account.equity, risk_percent, distance, symbol)
    if volume < symbol.volume_min:
        raise _RejectedError(
            f"calculated volume {volume} is below the minimum lot {symbol.volume_min}"
        )

    reason = f"approved {volume} lots at {risk_percent}% risk"
    if risk_percent < requested:
        reason += f" (capped from {requested}%)"
    return Decision(
        approved=True,
        reason=reason,
        volume=volume,
        stop_loss=stop_loss,
        take_profit=take_profit,
        details={
            "equity": str(account.equity),
            "risk_percent": str(risk_percent),
            "entry_price": str(entry),
            "stop_distance": str(distance),
        },
    )


def _to_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Snap a chart price to the broker's price grid. Sizing uses the snapped value."""
    return (price / tick_size).to_integral_value(rounding=ROUND_HALF_EVEN) * tick_size
