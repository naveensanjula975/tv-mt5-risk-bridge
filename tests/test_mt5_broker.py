import sys
from decimal import Decimal as D
from types import SimpleNamespace as Record

import pytest

from app.brokers import build_broker
from app.brokers.base import BrokerError
from app.brokers.mt5 import RETURN_CODES, MT5Broker
from app.models import Alert, AlertStatus, OrderRequest, OrderStatus, Side
from app.storage import Storage
from app.worker import TradeWorker
from tests.conftest import alert_body
from tests.fake_mt5 import CONSTANTS, FakeMT5

MAGIC = 777
SYMBOL = "XAUUSD.m"
ORDER = OrderRequest(
    symbol=SYMBOL,
    side=Side.BUY,
    volume=D("0.09"),
    stop_loss=D(1990),
    take_profit=D(2030),
    comment="tvbridge-1",
)


@pytest.fixture
def mt5(monkeypatch):
    module = FakeMT5()
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    return module


@pytest.fixture
def mt5_settings(make_settings):
    return make_settings(broker="mt5", mt5_magic=MAGIC, symbol_map={"XAUUSD": SYMBOL})


@pytest.fixture
def broker(mt5, mt5_settings):
    return MT5Broker(mt5_settings, sleep=lambda _: None)


def raw_position(ticket=1, magic=MAGIC, kind=0):
    return Record(
        ticket=ticket,
        symbol=SYMBOL,
        type=kind,
        magic=magic,
        volume=0.1,
        price_open=2000.0,
        sl=1990.0,
        tp=0.0,
        profit=-5.5,
    )


# --- Import and connection ---


def test_missing_package_gives_a_clear_error(monkeypatch, mt5_settings):
    monkeypatch.setitem(sys.modules, "MetaTrader5", None)
    with pytest.raises(BrokerError, match="only on Windows"):
        MT5Broker(mt5_settings)


def test_dry_run_never_imports_the_package(monkeypatch, settings):
    monkeypatch.setitem(sys.modules, "MetaTrader5", None)
    storage = Storage(":memory:")
    build_broker(settings, storage)
    storage.close()


def test_connects_once_and_passes_the_login(mt5, make_settings):
    settings = make_settings(
        broker="mt5", mt5_login=1234, mt5_password="pw", mt5_server="S", mt5_path="C:/t.exe"
    )
    broker = MT5Broker(settings)
    broker.connect()
    broker.connect()
    assert mt5.initialize_calls == [
        (("C:/t.exe",), {"timeout": 10_000, "login": 1234, "password": "pw", "server": "S"})
    ]


def test_connection_failures(mt5, broker):
    mt5.initialize_result = False
    with pytest.raises(BrokerError, match="could not start"):
        broker.connect()
    mt5.initialize_result = True
    mt5.terminal.connected = False
    with pytest.raises(BrokerError, match="not connected"):
        broker.connect()


def test_wrong_account_is_refused(mt5, make_settings):
    settings = make_settings(broker="mt5", mt5_login=1, mt5_password="pw", mt5_server="S")
    with pytest.raises(BrokerError, match="different account"):
        MT5Broker(settings).connect()


# --- Live account protection ---


@pytest.mark.parametrize("mode", [1, 2])
def test_non_demo_accounts_are_refused_by_default(mt5, broker, mode):
    mt5.account.trade_mode = mode
    mt5.positions = (raw_position(),)
    for operation in (
        broker.connect,
        broker.account_info,
        lambda: broker.open_position(ORDER),
        lambda: broker.close_position(broker.open_positions()[0]),
    ):
        with pytest.raises(BrokerError, match="ALLOW_LIVE_TRADING"):
            operation()
    assert mt5.calls == []


def test_switching_to_a_live_account_while_running_is_noticed(mt5, broker):
    broker.connect()
    mt5.account.trade_mode = mt5.ACCOUNT_TRADE_MODE_REAL
    with pytest.raises(BrokerError, match="ALLOW_LIVE_TRADING"):
        broker.open_position(ORDER)


def test_live_account_works_when_allowed(mt5, make_settings):
    mt5.account.trade_mode = mt5.ACCOUNT_TRADE_MODE_REAL
    broker = MT5Broker(make_settings(broker="mt5", allow_live_trading=True))
    assert broker.account_info().is_demo is False
    assert broker.open_position(ORDER).status is OrderStatus.FILLED


# --- Reading data ---


def test_account_info(mt5, broker):
    account = broker.account_info()
    assert account.account_id == "mt5:1234@Test-Demo"
    assert account.equity == D(10000)
    assert account.hedging
    mt5.account.margin_mode = mt5.ACCOUNT_MARGIN_MODE_RETAIL_NETTING
    assert not broker.account_info().hedging


def test_symbol_info(mt5, broker):
    raw = mt5.symbols[SYMBOL]
    raw.trade_stops_level = 50
    raw.trade_tick_value_loss = 1.1
    info = broker.symbol_info(SYMBOL)
    assert (info.bid, info.ask) == (D(2000), D("2000.2"))
    assert info.min_stop_distance == D("0.50")
    assert info.tick_value == D("1.1")
    assert info.volume_step == D("0.01")


@pytest.mark.parametrize(
    ("mode", "can_buy", "can_sell"),
    [(0, False, False), (1, True, False), (2, False, True), (3, False, False), (4, True, True)],
)
def test_symbol_trade_modes(mt5, broker, mode, can_buy, can_sell):
    mt5.symbols[SYMBOL].trade_mode = mode
    info = broker.symbol_info(SYMBOL)
    assert (info.can_buy, info.can_sell) == (can_buy, can_sell)


def test_hidden_symbol_is_selected(mt5, broker):
    mt5.symbols[SYMBOL].visible = False
    assert broker.symbol_info(SYMBOL).name == SYMBOL
    assert mt5.symbols[SYMBOL].visible


def test_unknown_symbol_missing_price_and_incomplete_data(mt5, broker):
    with pytest.raises(BrokerError, match="symbol_info failed"):
        broker.symbol_info("NOPE")
    mt5.symbols[SYMBOL].trade_tick_value = mt5.symbols[SYMBOL].trade_tick_value_loss = 0.0
    with pytest.raises(BrokerError, match="tick_value"):
        broker.symbol_info(SYMBOL)
    mt5.tick = Record(bid=0.0, ask=0.0)
    with pytest.raises(BrokerError, match="no current price"):
        broker.symbol_info(SYMBOL)


def test_positions_are_marked_by_magic_number(mt5, broker):
    assert broker.open_positions() == []
    mt5.positions = (raw_position(1), raw_position(2, magic=0, kind=1))
    ours, other = broker.open_positions()
    assert (ours.managed, ours.side, ours.stop_loss, ours.take_profit) == (
        True,
        Side.BUY,
        D(1990),
        None,
    )
    assert (other.managed, other.side) == (False, Side.SELL)


def test_position_read_error_is_not_mistaken_for_no_positions(mt5, broker):
    mt5.positions = None
    with pytest.raises(BrokerError, match="positions_get failed"):
        broker.open_positions()


# --- Orders ---


def test_open_checks_then_sends_the_same_request(mt5, broker):
    result = broker.open_position(ORDER)
    assert result.status is OrderStatus.FILLED
    assert (result.ticket, result.volume, result.price) == (555, D("0.09"), D("2000.21"))
    assert [kind for kind, _ in mt5.calls] == ["check", "send"]
    assert mt5.calls[0][1] == mt5.calls[1][1]
    assert mt5.sent()[0] == {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": SYMBOL,
        "volume": 0.09,
        "type": mt5.ORDER_TYPE_BUY,
        "price": 2000.2,
        "sl": 1990.0,
        "tp": 2030.0,
        "deviation": 20,
        "magic": MAGIC,
        "comment": "tvbridge-1",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_FOK,
    }


def test_failed_check_is_never_sent(mt5, broker):
    mt5.check = Record(retcode=10019)
    result = broker.open_position(ORDER)
    assert result.status is OrderStatus.REJECTED
    assert "not enough money (10019 NO_MONEY)" in result.message
    mt5.check = None
    with pytest.raises(BrokerError, match="order_check failed"):
        broker.open_position(ORDER)
    assert mt5.sent() == []


@pytest.mark.parametrize("retcode", [*RETURN_CODES, 99999])
def test_every_return_code_is_handled_and_sent_once(mt5, broker, retcode):
    mt5.send_result = Record(retcode=retcode, order=0, volume=0.05, price=0.0)
    result = broker.open_position(ORDER)
    expected = RETURN_CODES[retcode].status if retcode in RETURN_CODES else OrderStatus.UNKNOWN
    assert result.status is expected
    assert str(retcode) in result.message
    assert len(mt5.sent()) == 1


def test_only_done_codes_count_as_traded():
    traded = {
        code for code, info in RETURN_CODES.items() if info.status.value in ("filled", "partial")
    }
    assert traded == {10009, 10010}


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (-2, OrderStatus.REJECTED),
        (-8, OrderStatus.REJECTED),
        (-10002, OrderStatus.UNKNOWN),
        (-10005, OrderStatus.UNKNOWN),
    ],
)
def test_no_result_from_order_send(mt5, broker, error, status):
    mt5.send_result = None
    mt5.error = (error, "text")
    assert broker.open_position(ORDER).status is status


def test_exception_from_order_send_is_unknown(mt5, broker):
    mt5.send_result = OSError("pipe")
    assert broker.open_position(ORDER).status is OrderStatus.UNKNOWN


@pytest.mark.parametrize(
    ("execution", "flags", "filling"),
    [
        ("MARKET", 1, "FOK"),
        ("MARKET", 3, "FOK"),
        ("MARKET", 2, "IOC"),
        ("INSTANT", 0, "FOK"),
        ("REQUEST", 0, "FOK"),
        ("EXCHANGE", 2, "IOC"),
        ("EXCHANGE", 0, "RETURN"),
    ],
)
def test_filling_mode_follows_the_symbol(mt5, broker, execution, flags, filling):
    symbol = mt5.symbols[SYMBOL]
    symbol.trade_exemode = CONSTANTS[f"SYMBOL_TRADE_EXECUTION_{execution}"]
    symbol.filling_mode = flags
    broker.open_position(ORDER)
    assert mt5.sent()[0]["type_filling"] == CONSTANTS[f"ORDER_FILLING_{filling}"]


def test_no_supported_filling_mode(mt5, broker):
    mt5.symbols[SYMBOL].filling_mode = 0
    with pytest.raises(BrokerError, match="filling mode"):
        broker.open_position(ORDER)


def test_disabled_algorithmic_trading(mt5, broker):
    mt5.terminal.trade_allowed = False
    with pytest.raises(BrokerError, match="turned off"):
        broker.open_position(ORDER)
    mt5.terminal.trade_allowed = True
    mt5.account.trade_expert = False
    with pytest.raises(BrokerError, match="not allowed"):
        broker.open_position(ORDER)


@pytest.mark.parametrize(("kind", "opposite", "price"), [(0, 1, 2000.0), (1, 0, 2000.2)])
def test_close_sends_the_opposite_order_for_the_ticket(mt5, broker, kind, opposite, price):
    mt5.positions = (raw_position(42, kind=kind),)
    result = broker.close_position(broker.open_positions()[0])
    assert result.status is OrderStatus.FILLED
    assert result.ticket == 42
    request = mt5.sent()[0]
    assert (request["position"], request["type"], request["price"]) == (42, opposite, price)
    assert (request["volume"], request["magic"]) == (0.1, MAGIC)


def test_close_refuses_positions_of_others(mt5, broker):
    mt5.positions = (raw_position(1, magic=0),)
    # Even if the caller wrongly claims that the position is ours.
    position = broker.open_positions()[0].model_copy(update={"managed": True})
    with pytest.raises(BrokerError, match="not opened by this application"):
        broker.close_position(position)
    assert mt5.calls == []


def test_close_of_a_position_that_is_gone(mt5, broker):
    mt5.positions = (raw_position(),)
    position = broker.open_positions()[0]
    mt5.positions = ()
    assert "already closed" in broker.close_position(position).message
    assert mt5.calls == []


# --- With the worker, and against the real package ---


def test_alert_to_mt5_order_with_symbol_mapping(mt5, broker, mt5_settings, notifier, clock):
    storage = Storage(":memory:")
    worker = TradeWorker(mt5_settings, storage, broker, notifier, clock)
    # The chart price is ignored: MT5 uses its own quote.
    storage.add_alert(Alert.model_validate(alert_body(clock, price=1)))
    worker.process_next()
    assert storage.get_alert("a-1").status is AlertStatus.EXECUTED
    assert mt5.sent()[0]["symbol"] == SYMBOL
    assert mt5.sent()[0]["volume"] == 0.09
    storage.close()


def test_constants_match_the_real_package():
    real = pytest.importorskip("MetaTrader5", reason="MetaTrader5 is available only on Windows")
    for name, value in CONSTANTS.items():
        assert getattr(real, name) == value, name
    for code, info in RETURN_CODES.items():
        # The package does not define 10046, so only compare names it has.
        assert getattr(real, f"TRADE_RETCODE_{info.name}", code) == code
