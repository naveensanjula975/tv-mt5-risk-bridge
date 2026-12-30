"""A simulated broker. It is the default and never sends a real order.

It has no market data feed. The only prices it knows are the ones in alerts, so open
positions are revalued, and stops are checked, only when an alert for that symbol arrives.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, Field

from app.brokers.base import Broker, BrokerError
from app.models import (
    AccountInfo,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Position,
    Side,
    SymbolInfo,
)

STATE_KEY = "dry_run"


def _spec(tick_size: str, tick_value: str, spread: str) -> SymbolInfo:
    return SymbolInfo(
        tick_size=Decimal(tick_size),
        tick_value=Decimal(tick_value),
        volume_min=Decimal("0.01"),
        volume_max=Decimal(100),
        volume_step=Decimal("0.01"),
        spread=Decimal(spread),
    )


# Typical contract sizes for a USD account. Real brokers differ; these are only for simulation.
DEFAULT_SYMBOLS: dict[str, SymbolInfo] = {
    "EURUSD": _spec("0.00001", "1", "0.0001"),
    "GBPUSD": _spec("0.00001", "1", "0.0001"),
    "AUDUSD": _spec("0.00001", "1", "0.0001"),
    "XAUUSD": _spec("0.01", "1", "0.20"),
}


class StateStore(Protocol):
    def get_state(self, key: str) -> str | None: ...

    def set_state(self, key: str, value: str) -> None: ...


class _State(BaseModel):
    balance: Decimal
    next_ticket: int = 1
    prices: dict[str, Decimal] = Field(default_factory=dict)
    positions: dict[int, Position] = Field(default_factory=dict)


class DryRunBroker(Broker):
    """Keeps a simulated balance and positions, saved so that they survive a restart."""

    def __init__(
        self, store: StateStore, balance: Decimal, symbols: Mapping[str, SymbolInfo]
    ) -> None:
        self._store = store
        self._symbols = {
            name: spec.model_copy(update={"name": name}) for name, spec in symbols.items()
        }
        saved = store.get_state(STATE_KEY)
        self._state = (
            _State(balance=balance) if saved is None else _State.model_validate_json(saved)
        )

    def connect(self) -> None:
        """Nothing to connect to."""

    def disconnect(self) -> None:
        """Nothing to disconnect from."""

    def account_info(self) -> AccountInfo:
        profit = sum((p.profit for p in self.open_positions()), Decimal(0))
        return AccountInfo(
            account_id="dry_run",
            balance=self._state.balance,
            equity=self._state.balance + profit,
            currency="USD",
            is_demo=True,
            hedging=True,
        )

    def symbol_info(self, symbol: str) -> SymbolInfo:
        spec = self._spec(symbol)
        bid = self._state.prices.get(symbol)
        if bid is None:
            raise BrokerError(f"no price for {symbol}: dry-run alerts need a price field")
        return spec.model_copy(update={"bid": bid, "ask": bid + spec.spread})

    def open_positions(self) -> list[Position]:
        return [
            p.model_copy(update={"profit": self._profit(p, self._exit_price(p))})
            for p in self._state.positions.values()
        ]

    def open_position(self, request: OrderRequest) -> OrderResult:
        quote = self.symbol_info(request.symbol)
        price = quote.ask if request.side is Side.BUY else quote.bid
        assert price is not None  # noqa: S101 - symbol_info always sets both prices
        ticket = self._state.next_ticket
        self._state.positions[ticket] = Position(
            ticket=ticket,
            symbol=request.symbol,
            side=request.side,
            volume=request.volume,
            price_open=price,
            stop_loss=request.stop_loss,
            take_profit=request.take_profit,
        )
        self._state.next_ticket += 1
        self._save()
        return OrderResult(
            status=OrderStatus.FILLED,
            message="simulated fill",
            ticket=ticket,
            volume=request.volume,
            price=price,
        )

    def close_position(self, position: Position) -> OrderResult:
        held = self._state.positions.get(position.ticket)
        if held is None:
            return OrderResult(
                status=OrderStatus.REJECTED,
                message="position is already closed",
                ticket=position.ticket,
            )
        price = self._exit_price(held)
        self._settle(held, price)
        self._save()
        return OrderResult(
            status=OrderStatus.FILLED,
            message="simulated close",
            ticket=held.ticket,
            volume=held.volume,
            price=price,
        )

    def observe_price(self, symbol: str, price: Decimal) -> None:
        """Update the bid, then close positions whose stop or target has been reached."""
        if symbol not in self._symbols:
            return
        self._state.prices[symbol] = price
        for position in list(self._state.positions.values()):
            if position.symbol != symbol:
                continue
            direction = 1 if position.side is Side.BUY else -1
            exit_price = self._exit_price(position)
            stop, target = position.stop_loss, position.take_profit
            if stop is not None and (exit_price - stop) * direction <= 0:
                self._settle(position, stop)
            elif target is not None and (exit_price - target) * direction >= 0:
                self._settle(position, target)
        self._save()

    def _spec(self, symbol: str) -> SymbolInfo:
        try:
            return self._symbols[symbol]
        except KeyError:
            raise BrokerError(
                f"unknown dry-run symbol {symbol}: add it to DRY_RUN_SYMBOLS"
            ) from None

    def _exit_price(self, position: Position) -> Decimal:
        bid = self._state.prices[position.symbol]
        spread = self._spec(position.symbol).spread
        return bid if position.side is Side.BUY else bid + spread

    def _profit(self, position: Position, exit_price: Decimal) -> Decimal:
        spec = self._spec(position.symbol)
        move = exit_price - position.price_open
        if position.side is Side.SELL:
            move = -move
        return move / spec.tick_size * spec.tick_value * position.volume

    def _settle(self, position: Position, price: Decimal) -> None:
        self._state.balance += self._profit(position, price)
        del self._state.positions[position.ticket]

    def _save(self) -> None:
        self._store.set_state(STATE_KEY, self._state.model_dump_json())
