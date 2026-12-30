"""A stand-in for the MetaTrader5 module, so the MT5 broker can be tested on any platform.

Constant values match the official package. Behaviour follows the MQL5 docs: read functions
return None on error, and order_check returns retcode 0 when a request passes.
"""

from types import ModuleType
from types import SimpleNamespace as Record

CONSTANTS = {
    "POSITION_TYPE_BUY": 0,
    "POSITION_TYPE_SELL": 1,
    "ORDER_TYPE_BUY": 0,
    "ORDER_TYPE_SELL": 1,
    "ORDER_FILLING_FOK": 0,
    "ORDER_FILLING_IOC": 1,
    "ORDER_FILLING_RETURN": 2,
    "ORDER_TIME_GTC": 0,
    "TRADE_ACTION_DEAL": 1,
    "SYMBOL_TRADE_MODE_DISABLED": 0,
    "SYMBOL_TRADE_MODE_LONGONLY": 1,
    "SYMBOL_TRADE_MODE_SHORTONLY": 2,
    "SYMBOL_TRADE_MODE_CLOSEONLY": 3,
    "SYMBOL_TRADE_MODE_FULL": 4,
    "SYMBOL_TRADE_EXECUTION_REQUEST": 0,
    "SYMBOL_TRADE_EXECUTION_INSTANT": 1,
    "SYMBOL_TRADE_EXECUTION_MARKET": 2,
    "SYMBOL_TRADE_EXECUTION_EXCHANGE": 3,
    "ACCOUNT_TRADE_MODE_DEMO": 0,
    "ACCOUNT_TRADE_MODE_CONTEST": 1,
    "ACCOUNT_TRADE_MODE_REAL": 2,
    "ACCOUNT_MARGIN_MODE_RETAIL_NETTING": 0,
    "ACCOUNT_MARGIN_MODE_EXCHANGE": 1,
    "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING": 2,
    "RES_E_INVALID_PARAMS": -2,
    "RES_E_UNSUPPORTED": -7,
    "RES_E_AUTO_TRADING_DISABLED": -8,
}


class FakeMT5(ModuleType):
    def __init__(self) -> None:
        super().__init__("MetaTrader5")
        for name, value in CONSTANTS.items():
            setattr(self, name, value)
        self.error = (1, "Success")
        self.initialized = False
        self.initialize_result = True
        self.initialize_calls = []
        self.terminal = Record(connected=True, trade_allowed=True)
        self.account = Record(
            login=1234,
            server="Test-Demo",
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
            margin_mode=self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
            trade_allowed=True,
            trade_expert=True,
            balance=10000.0,
            equity=10000.0,
            currency="USD",
        )
        self.symbols = {
            "XAUUSD.m": Record(
                name="XAUUSD.m",
                visible=True,
                trade_mode=self.SYMBOL_TRADE_MODE_FULL,
                trade_exemode=self.SYMBOL_TRADE_EXECUTION_MARKET,
                filling_mode=1,
                point=0.01,
                trade_stops_level=0,
                trade_tick_size=0.01,
                trade_tick_value=1.0,
                trade_tick_value_loss=1.0,
                volume_min=0.01,
                volume_max=50.0,
                volume_step=0.01,
            )
        }
        self.tick = Record(bid=2000.0, ask=2000.2)
        self.positions = ()
        self.check = Record(retcode=0, comment="Done")
        self.send_result = Record(retcode=10009, order=555, volume=0.09, price=2000.21)
        self.calls = []

    def initialize(self, *args, **kwargs):
        self.initialize_calls.append((args, kwargs))
        self.initialized = self.initialize_result
        return self.initialize_result

    def shutdown(self):
        self.initialized = False

    def last_error(self):
        return self.error

    def terminal_info(self):
        return self.terminal if self.initialized else None

    def account_info(self):
        return self.account

    def symbol_info(self, symbol):
        return self.symbols.get(symbol)

    def symbol_select(self, symbol, enable=None):
        self.symbols[symbol].visible = bool(enable)
        return True

    def symbol_info_tick(self, symbol):
        return self.tick

    def positions_get(self, *, symbol=None, ticket=None):
        if self.positions is None or ticket is None:
            return self.positions
        return tuple(p for p in self.positions if p.ticket == ticket)

    def order_check(self, request):
        self.calls.append(("check", dict(request)))
        return self.check

    def order_send(self, request):
        self.calls.append(("send", dict(request)))
        if isinstance(self.send_result, Exception):
            raise self.send_result
        return self.send_result

    def sent(self):
        return [request for kind, request in self.calls if kind == "send"]
