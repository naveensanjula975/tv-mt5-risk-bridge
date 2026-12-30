"""The interface every broker implements."""

from abc import ABC, abstractmethod
from decimal import Decimal

from app.models import AccountInfo, OrderRequest, OrderResult, Position, SymbolInfo


class BrokerError(Exception):
    """The broker could not provide data or refused an operation. Nothing was traded."""


class Broker(ABC):
    """Called only from the worker thread, so implementations need no locking.

    Read methods raise BrokerError instead of returning partial data. Order methods return
    an OrderResult, and use OrderStatus.UNKNOWN when it is unclear whether a trade happened.
    """

    @abstractmethod
    def connect(self) -> None:
        """Connect, or confirm that the connection is still good. Safe to call repeatedly."""

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def account_info(self) -> AccountInfo: ...

    @abstractmethod
    def symbol_info(self, symbol: str) -> SymbolInfo:
        """Return contract details with a current bid and ask."""

    @abstractmethod
    def open_positions(self) -> list[Position]:
        """Return all open positions, including those this application did not open."""

    @abstractmethod
    def open_position(self, request: OrderRequest) -> OrderResult: ...

    @abstractmethod
    def close_position(self, position: Position) -> OrderResult:
        """Close a position in full. Must refuse positions this application did not open."""

    def observe_price(self, symbol: str, price: Decimal) -> None:  # noqa: B027
        """Receive the chart price from an alert. Brokers with live quotes ignore it."""
