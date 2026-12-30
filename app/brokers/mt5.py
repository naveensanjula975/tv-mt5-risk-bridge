"""MetaTrader 5 broker. It needs Windows and a running MetaTrader 5 terminal.

The MetaTrader5 package is imported only when an MT5Broker is created, so the rest of the
application works on any platform.
"""

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, NamedTuple

from pydantic import ValidationError

from app.brokers.base import Broker, BrokerError
from app.config import Settings
from app.models import (
    AccountInfo,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Position,
    Side,
    SymbolInfo,
)

# Flags of a symbol's filling_mode, from the MQL5 docs for SYMBOL_FILLING_MODE.
# The Python package does not define them.
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2

# The docs show retcode 0 for a request that passes order_check. Any other value is a refusal.
ORDER_CHECK_PASSED = 0


class ReturnCode(NamedTuple):
    name: str
    status: OrderStatus
    text: str


_FILLED, _PARTIAL = OrderStatus.FILLED, OrderStatus.PARTIAL
_REJECTED, _UNKNOWN = OrderStatus.REJECTED, OrderStatus.UNKNOWN

# Every trade server return code in the MQL5 docs. UNKNOWN is used where the trade may still
# have happened, so that a person checks instead of the application guessing.
RETURN_CODES: dict[int, ReturnCode] = {
    10004: ReturnCode("REQUOTE", _REJECTED, "requote"),
    10006: ReturnCode("REJECT", _REJECTED, "request rejected"),
    10007: ReturnCode("CANCEL", _REJECTED, "request canceled by trader"),
    10008: ReturnCode("PLACED", _UNKNOWN, "order placed but the fill is not confirmed"),
    10009: ReturnCode("DONE", _FILLED, "request completed"),
    10010: ReturnCode("DONE_PARTIAL", _PARTIAL, "only part of the request was completed"),
    10011: ReturnCode("ERROR", _UNKNOWN, "request processing error"),
    10012: ReturnCode("TIMEOUT", _UNKNOWN, "request canceled by timeout"),
    10013: ReturnCode("INVALID", _REJECTED, "invalid request"),
    10014: ReturnCode("INVALID_VOLUME", _REJECTED, "invalid volume"),
    10015: ReturnCode("INVALID_PRICE", _REJECTED, "invalid price"),
    10016: ReturnCode("INVALID_STOPS", _REJECTED, "invalid stops"),
    10017: ReturnCode("TRADE_DISABLED", _REJECTED, "trading is disabled"),
    10018: ReturnCode("MARKET_CLOSED", _REJECTED, "market is closed"),
    10019: ReturnCode("NO_MONEY", _REJECTED, "not enough money"),
    10020: ReturnCode("PRICE_CHANGED", _REJECTED, "prices changed"),
    10021: ReturnCode("PRICE_OFF", _REJECTED, "no quotes to process the request"),
    10022: ReturnCode("INVALID_EXPIRATION", _REJECTED, "invalid expiration date"),
    10023: ReturnCode("ORDER_CHANGED", _UNKNOWN, "order state changed"),
    10024: ReturnCode("TOO_MANY_REQUESTS", _REJECTED, "too many requests"),
    10025: ReturnCode("NO_CHANGES", _REJECTED, "no changes in the request"),
    10026: ReturnCode("SERVER_DISABLES_AT", _REJECTED, "autotrading disabled by the server"),
    10027: ReturnCode("CLIENT_DISABLES_AT", _REJECTED, "autotrading disabled in the terminal"),
    10028: ReturnCode("LOCKED", _UNKNOWN, "request locked for processing"),
    10029: ReturnCode("FROZEN", _REJECTED, "order or position is frozen"),
    10030: ReturnCode("INVALID_FILL", _REJECTED, "invalid filling mode"),
    10031: ReturnCode("CONNECTION", _UNKNOWN, "no connection with the trade server"),
    10032: ReturnCode("ONLY_REAL", _REJECTED, "allowed only for live accounts"),
    10033: ReturnCode("LIMIT_ORDERS", _REJECTED, "pending order limit reached"),
    10034: ReturnCode("LIMIT_VOLUME", _REJECTED, "volume limit for the symbol reached"),
    10035: ReturnCode("INVALID_ORDER", _REJECTED, "incorrect or prohibited order type"),
    10036: ReturnCode("POSITION_CLOSED", _REJECTED, "position is already closed"),
    10038: ReturnCode("INVALID_CLOSE_VOLUME", _REJECTED, "close volume exceeds the position"),
    10039: ReturnCode("CLOSE_ORDER_EXIST", _REJECTED, "a close order already exists"),
    10040: ReturnCode("LIMIT_POSITIONS", _REJECTED, "open position limit reached"),
    10041: ReturnCode("REJECT_CANCEL", _REJECTED, "pending order rejected and canceled"),
    10042: ReturnCode("LONG_ONLY", _REJECTED, "only long positions are allowed"),
    10043: ReturnCode("SHORT_ONLY", _REJECTED, "only short positions are allowed"),
    10044: ReturnCode("CLOSE_ONLY", _REJECTED, "only closing is allowed"),
    10045: ReturnCode("FIFO_CLOSE", _REJECTED, "positions must be closed in FIFO order"),
    10046: ReturnCode("HEDGE_PROHIBITED", _REJECTED, "opposite positions are not allowed"),
}


def _decimal(value: float) -> Decimal:
    """Convert through text, so 0.01 stays 0.01 instead of its binary approximation."""
    return Decimal(str(value))


def _optional_price(value: float) -> Decimal | None:
    """MT5 uses 0.0 for "not set"."""
    return _decimal(value) if value else None


class MT5Broker(Broker):
    def __init__(self, settings: Settings, sleep: Callable[[float], None] = time.sleep) -> None:
        try:
            import MetaTrader5
        except ImportError as exc:
            raise BrokerError(
                "the MetaTrader5 package is not installed; it is available only on Windows"
            ) from exc
        self._mt5: Any = MetaTrader5
        self._settings = settings
        self._sleep = sleep

    # --- Connection and account ---

    def connect(self) -> None:
        terminal = self._read("terminal_info", required=False)
        if terminal is None:
            self._initialize()
            terminal = self._read("terminal_info")
        if not terminal.connected:
            raise BrokerError("the terminal is not connected to the trade server")
        self._account()

    def _initialize(self) -> None:
        options: dict[str, Any] = {"timeout": self._settings.mt5_timeout_ms}
        if self._settings.mt5_login is not None and self._settings.mt5_password is not None:
            options["login"] = self._settings.mt5_login
            options["password"] = self._settings.mt5_password.get_secret_value()
            options["server"] = self._settings.mt5_server
        path = (self._settings.mt5_path,) if self._settings.mt5_path else ()
        try:
            started = self._mt5.initialize(*path, **options)
        except Exception as exc:
            raise BrokerError(f"initialize raised {type(exc).__name__}") from exc
        if not started:
            raise BrokerError(f"could not start MetaTrader 5: {self._last_error()}")

    def disconnect(self) -> None:
        self._mt5.shutdown()

    def _account(self) -> Any:
        """Read the account and refuse one we must not trade on.

        This runs before every order, because the account can be changed in the terminal.
        """
        account = self._read("account_info")
        expected = self._settings.mt5_login
        if expected is not None and account.login != expected:
            raise BrokerError("the terminal is logged in to a different account than MT5_LOGIN")
        is_demo = account.trade_mode == self._mt5.ACCOUNT_TRADE_MODE_DEMO
        if not is_demo and not self._settings.allow_live_trading:
            raise BrokerError("this is not a demo account and ALLOW_LIVE_TRADING is false")
        return account

    def account_info(self) -> AccountInfo:
        account = self._account()
        return AccountInfo(
            account_id=f"mt5:{account.login}@{account.server}",
            balance=_decimal(account.balance),
            equity=_decimal(account.equity),
            currency=account.currency,
            is_demo=account.trade_mode == self._mt5.ACCOUNT_TRADE_MODE_DEMO,
            hedging=account.margin_mode == self._mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
        )

    # --- Market data and positions ---

    def symbol_info(self, symbol: str) -> SymbolInfo:
        info, tick = self._quote(symbol)
        mode = info.trade_mode
        full = mode == self._mt5.SYMBOL_TRADE_MODE_FULL
        try:
            return SymbolInfo(
                name=symbol,
                tick_size=_decimal(info.trade_tick_size),
                # The larger of the two values gives the smaller, safer volume.
                tick_value=_decimal(max(info.trade_tick_value, info.trade_tick_value_loss)),
                volume_min=_decimal(info.volume_min),
                volume_max=_decimal(info.volume_max),
                volume_step=_decimal(info.volume_step),
                min_stop_distance=_decimal(info.point) * info.trade_stops_level,
                can_buy=full or mode == self._mt5.SYMBOL_TRADE_MODE_LONGONLY,
                can_sell=full or mode == self._mt5.SYMBOL_TRADE_MODE_SHORTONLY,
                bid=_decimal(tick.bid),
                ask=_decimal(tick.ask),
            )
        except ValidationError as exc:
            fields = ", ".join(str(error["loc"][0]) for error in exc.errors())
            raise BrokerError(f"incomplete data for {symbol}: {fields}") from exc

    def _quote(self, symbol: str) -> tuple[Any, Any]:
        info = self._read("symbol_info", symbol)
        if not info.visible:
            if not self._mt5.symbol_select(symbol, True):
                raise BrokerError(f"could not select {symbol}: {self._last_error()}")
            info = self._read("symbol_info", symbol)
        # A symbol that was just selected can take a moment to receive its first price.
        for attempt in range(10):
            tick = self._read("symbol_info_tick", symbol, required=False)
            if tick is not None and tick.bid > 0 and tick.ask > 0:
                return info, tick
            if attempt < 9:
                self._sleep(0.1)
        raise BrokerError(f"no current price for {symbol}")

    def open_positions(self) -> list[Position]:
        return [self._to_position(raw) for raw in self._read("positions_get")]

    def _to_position(self, raw: Any) -> Position:
        return Position(
            ticket=raw.ticket,
            symbol=raw.symbol,
            side=Side.BUY if raw.type == self._mt5.POSITION_TYPE_BUY else Side.SELL,
            volume=_decimal(raw.volume),
            price_open=_decimal(raw.price_open),
            stop_loss=_optional_price(raw.sl),
            take_profit=_optional_price(raw.tp),
            profit=_decimal(raw.profit),
            managed=raw.magic == self._settings.mt5_magic,
        )

    # --- Orders ---

    def open_position(self, request: OrderRequest) -> OrderResult:
        self._require_trading()
        order = self._market_order(request.symbol, request.side, request.volume)
        order["sl"] = float(request.stop_loss)
        if request.take_profit is not None:
            order["tp"] = float(request.take_profit)
        order["comment"] = request.comment
        return self._execute(order)

    def close_position(self, position: Position) -> OrderResult:
        self._require_trading()
        # Read the position again: it may have changed, and its magic number must be ours.
        found = self._read("positions_get", ticket=position.ticket)
        if not found:
            return OrderResult(
                status=OrderStatus.REJECTED,
                message="position is already closed",
                ticket=position.ticket,
            )
        current = self._to_position(found[0])
        if not current.managed:
            raise BrokerError(f"position {position.ticket} was not opened by this application")
        side = Side.SELL if current.side is Side.BUY else Side.BUY
        order = self._market_order(current.symbol, side, current.volume)
        order["position"] = current.ticket
        order["comment"] = "tvbridge-close"
        result = self._execute(order)
        return result.model_copy(update={"ticket": current.ticket})

    def _require_trading(self) -> None:
        self.connect()
        if not self._read("terminal_info").trade_allowed:
            raise BrokerError("algorithmic trading is turned off in the terminal")
        account = self._account()
        if not account.trade_allowed or not account.trade_expert:
            raise BrokerError("algorithmic trading is not allowed on this account")

    def _market_order(self, symbol: str, side: Side, volume: Decimal) -> dict[str, Any]:
        info, tick = self._quote(symbol)
        buying = side is Side.BUY
        return {
            "action": self._mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(volume),
            "type": self._mt5.ORDER_TYPE_BUY if buying else self._mt5.ORDER_TYPE_SELL,
            "price": tick.ask if buying else tick.bid,
            "deviation": self._settings.mt5_deviation_points,
            "magic": self._settings.mt5_magic,
            "type_time": self._mt5.ORDER_TIME_GTC,
            "type_filling": self._filling_mode(info),
        }

    def _filling_mode(self, info: Any) -> int:
        """Choose a filling mode the symbol allows, preferring all-or-nothing.

        With instant and request execution, Fill or Kill is always allowed. With market and
        exchange execution, it depends on the symbol's flags. RETURN is never allowed with
        market execution.
        """
        always_allowed = (
            self._mt5.SYMBOL_TRADE_EXECUTION_INSTANT,
            self._mt5.SYMBOL_TRADE_EXECUTION_REQUEST,
        )
        if info.trade_exemode in always_allowed or info.filling_mode & SYMBOL_FILLING_FOK:
            return int(self._mt5.ORDER_FILLING_FOK)
        if info.filling_mode & SYMBOL_FILLING_IOC:
            return int(self._mt5.ORDER_FILLING_IOC)
        if info.trade_exemode == self._mt5.SYMBOL_TRADE_EXECUTION_EXCHANGE:
            return int(self._mt5.ORDER_FILLING_RETURN)
        raise BrokerError(f"no supported filling mode for {info.name}")

    def _execute(self, order: dict[str, Any]) -> OrderResult:
        """Check an order and send it once. A failed or unclear order is never sent again."""
        check = self._read("order_check", order)
        if check.retcode != ORDER_CHECK_PASSED:
            return OrderResult(
                status=OrderStatus.REJECTED,
                message=f"order_check refused: {_explain(check.retcode)}",
                retcode=check.retcode,
            )
        try:
            result = self._mt5.order_send(order)
        except Exception as exc:
            return OrderResult(
                status=OrderStatus.UNKNOWN,
                message=f"order_send raised {type(exc).__name__}: check the terminal",
            )
        if result is None:
            return self._no_result()

        known = RETURN_CODES.get(result.retcode)
        status = known.status if known else OrderStatus.UNKNOWN
        volume = None
        if status in (OrderStatus.FILLED, OrderStatus.PARTIAL):
            volume = _decimal(result.volume)
            if not volume and status is OrderStatus.FILLED:
                volume = _decimal(order["volume"])
        message = _explain(result.retcode)
        if status is OrderStatus.UNKNOWN:
            message += ": check the terminal for this order"
        return OrderResult(
            status=status,
            message=message,
            ticket=result.order or None,
            volume=volume,
            price=_optional_price(result.price),
            retcode=result.retcode,
        )

    def _no_result(self) -> OrderResult:
        """order_send returned None. Only a few errors prove that nothing was sent."""
        code, _ = error = self._last_error()
        not_sent = (
            self._mt5.RES_E_INVALID_PARAMS,
            self._mt5.RES_E_UNSUPPORTED,
            self._mt5.RES_E_AUTO_TRADING_DISABLED,
        )
        if code in not_sent:
            return OrderResult(status=OrderStatus.REJECTED, message=f"order was not sent: {error}")
        return OrderResult(
            status=OrderStatus.UNKNOWN,
            message=f"order_send gave no result {error}: check the terminal",
        )

    # --- Helpers ---

    def _read(self, function: str, *args: Any, required: bool = True, **kwargs: Any) -> Any:
        """Call an MT5 function that returns None on error."""
        try:
            value = getattr(self._mt5, function)(*args, **kwargs)
        except Exception as exc:
            raise BrokerError(f"{function} raised {type(exc).__name__}") from exc
        if value is None and required:
            raise BrokerError(f"{function} failed: {self._last_error()}")
        return value

    def _last_error(self) -> tuple[int, str]:
        code, text = self._mt5.last_error()
        return code, text


def _explain(retcode: int) -> str:
    known = RETURN_CODES.get(retcode)
    return f"{known.text} ({retcode} {known.name})" if known else f"unknown return code {retcode}"
