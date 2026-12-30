"""Worker tests that call process_next() directly, without starting the thread."""

from decimal import Decimal as D

import pytest

from app.brokers.base import Broker, BrokerError
from app.brokers.dry_run import DEFAULT_SYMBOLS
from app.models import (
    AccountInfo,
    Alert,
    AlertStatus,
    OrderResult,
    OrderStatus,
    Position,
    Side,
)
from app.storage import Storage
from app.worker import TradeWorker
from tests.conftest import alert_body


class FakeBroker(Broker):
    """A broker whose answers and failures are set by each test."""

    def __init__(self):
        self.equity = D(10000)
        self.positions = []
        self.opened = []
        self.closed = []
        self.fail = {}
        self.result = OrderResult(
            status=OrderStatus.FILLED, message="ok", ticket=7, volume=D("0.09"), price=D(2000)
        )

    def _maybe_fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def connect(self):
        self._maybe_fail("connect")

    def disconnect(self):
        pass

    def account_info(self):
        self._maybe_fail("account_info")
        return AccountInfo(
            account_id="fake",
            balance=D(10000),
            equity=self.equity,
            currency="USD",
            is_demo=True,
            hedging=True,
        )

    def symbol_info(self, symbol):
        self._maybe_fail("symbol_info")
        quote = {"name": symbol, "bid": D(2000), "ask": D("2000.20")}
        return DEFAULT_SYMBOLS["XAUUSD"].model_copy(update=quote)

    def open_positions(self):
        self._maybe_fail("open_positions")
        return list(self.positions)

    def open_position(self, request):
        self.opened.append(request)
        self._maybe_fail("open_position")
        return self.result

    def close_position(self, position):
        self.closed.append(position.ticket)
        self._maybe_fail("close_position")
        return self.result


@pytest.fixture
def storage():
    store = Storage(":memory:")
    yield store
    store.close()


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def worker(settings, storage, broker, notifier, clock):
    return TradeWorker(settings, storage, broker, notifier, clock)


@pytest.fixture
def process(storage, worker, clock):
    def run(alert_id="a-1", **changes):
        storage.add_alert(Alert.model_validate(alert_body(clock, alert_id, **changes)))
        assert worker.process_next()
        return storage.get_alert(alert_id)

    return run


def held(ticket, symbol="XAUUSD", managed=True):
    return Position(
        ticket=ticket,
        symbol=symbol,
        side=Side.BUY,
        volume=D("0.1"),
        price_open=D(2000),
        managed=managed,
    )


def test_nothing_to_do(worker):
    assert worker.process_next() is False


def test_entry_is_sized_sent_and_recorded(process, broker, storage, notifier):
    alert = process()
    assert alert.status is AlertStatus.EXECUTED
    request = broker.opened[0]
    assert (request.symbol, request.side, request.volume) == ("XAUUSD", Side.BUY, D("0.09"))
    assert (request.stop_loss, request.take_profit) == (D(1990), D(2030))
    assert storage.list_decisions()[0]["approved"] == 1
    assert storage.list_orders()[0]["status"] == "filled"
    assert len(notifier.messages) == 1


def test_symbol_mapping_reaches_the_broker(make_settings, storage, broker, notifier, clock):
    settings = make_settings(symbol_map={"XAUUSD": "XAUUSD.m"})
    worker = TradeWorker(settings, storage, broker, notifier, clock)
    storage.add_alert(Alert.model_validate(alert_body(clock)))
    worker.process_next()
    assert broker.opened[0].symbol == "XAUUSD.m"
    broker.positions = [held(1, "XAUUSD.m"), held(2, "XAUUSD")]
    storage.add_alert(Alert.model_validate(alert_body(clock, "a-2", action="close")))
    worker.process_next()
    assert broker.closed == [1]


@pytest.mark.parametrize("step", ["connect", "account_info", "symbol_info", "open_positions"])
@pytest.mark.parametrize("error", [BrokerError("offline"), RuntimeError("bug")])
def test_missing_data_rejects_the_trade(process, broker, storage, step, error):
    broker.fail[step] = error
    alert = process()
    assert alert.status is AlertStatus.REJECTED
    assert alert.reason
    assert storage.list_decisions()[0]["reason"] == alert.reason
    assert broker.opened == []


def test_rejection_reason_is_saved_and_notified(process, broker, notifier):
    alert = process(stop_loss=None)
    assert alert.status is AlertStatus.REJECTED
    assert alert.reason == "stop loss is missing"
    assert "stop loss is missing" in notifier.messages[0]
    assert broker.opened == []


def test_alert_that_waited_too_long_is_rejected(storage, worker, broker, clock):
    storage.add_alert(Alert.model_validate(alert_body(clock)))
    clock.advance(seconds=61)
    worker.process_next()
    assert "expired" in storage.get_alert("a-1").reason
    assert broker.opened == []


def test_kill_switch_blocks_entries_but_not_closes(process, broker, storage):
    storage.set_kill_switch(True)
    assert process("a-1").reason == "kill switch is on"
    assert broker.opened == []
    broker.positions = [held(1)]
    assert process("a-2", action="close", stop_loss=None).status is AlertStatus.EXECUTED
    assert broker.closed == [1]


def test_kill_switch_turned_on_during_the_checks(process, broker, storage, monkeypatch):
    original = broker.open_positions

    def turn_on():
        storage.set_kill_switch(True)
        return original()

    monkeypatch.setattr(broker, "open_positions", turn_on)
    assert process().reason == "kill switch is on"
    assert broker.opened == []


def test_daily_loss_limit_and_reset(process, broker, worker, clock):
    worker.check_broker()
    broker.equity = D(9700)
    assert "daily loss limit" in process("a-1").reason
    clock.advance(hours=12)
    assert process("a-2").status is AlertStatus.EXECUTED


def test_total_drawdown_survives_the_daily_reset(process, broker, worker, clock):
    worker.check_broker()
    clock.advance(days=1)
    broker.equity = D(9000)
    worker.check_broker()
    assert "drawdown limit" in process().reason


def test_zero_equity_reading_does_not_become_a_reference_point(worker, broker, storage):
    broker.equity = D(0)
    worker.check_broker()
    assert storage.get_equity("fake") is None


def test_close_only_touches_our_positions_on_the_symbol(process, broker):
    broker.positions = [held(1), held(2, managed=False), held(3, "EURUSD"), held(4)]
    assert process(action="close").status is AlertStatus.EXECUTED
    assert broker.closed == [1, 4]


def test_close_with_nothing_open_is_skipped(process):
    alert = process(action="close")
    assert alert.status is AlertStatus.SKIPPED
    assert "no open position" in alert.reason


def test_close_reports_a_broker_failure(process, broker, notifier):
    broker.fail["open_positions"] = BrokerError("offline")
    assert process(action="close").status is AlertStatus.FAILED
    assert "may still be open" in notifier.messages[0]


def test_one_failed_close_does_not_stop_the_others(process, broker):
    broker.positions = [held(1), held(2)]
    broker.fail["close_position"] = BrokerError("refused")
    alert = process(action="close")
    assert alert.status is AlertStatus.FAILED
    assert broker.closed == [1, 2]


@pytest.mark.parametrize(
    ("order_status", "alert_status"),
    [
        (OrderStatus.PARTIAL, AlertStatus.EXECUTED),
        (OrderStatus.REJECTED, AlertStatus.FAILED),
        (OrderStatus.UNKNOWN, AlertStatus.NEEDS_REVIEW),
    ],
)
def test_entry_outcomes(process, broker, order_status, alert_status):
    broker.result = broker.result.model_copy(update={"status": order_status})
    assert process().status is alert_status


@pytest.mark.parametrize("order_status", [OrderStatus.PARTIAL, OrderStatus.UNKNOWN])
def test_incomplete_close_needs_review(process, broker, order_status):
    broker.positions = [held(1)]
    broker.result = broker.result.model_copy(update={"status": order_status})
    assert process(action="close").status is AlertStatus.NEEDS_REVIEW


def test_unexpected_error_while_sending_is_never_retried(process, broker, storage, worker):
    broker.fail["open_position"] = OSError("pipe closed")
    assert process().status is AlertStatus.NEEDS_REVIEW
    assert storage.list_orders()[0]["status"] == "unknown"
    assert worker.process_next() is False
    assert len(broker.opened) == 1


def test_interrupted_alert_is_flagged_and_not_resent(storage, worker, broker, notifier, clock):
    storage.add_alert(Alert.model_validate(alert_body(clock)))
    storage.claim_next_alert()
    worker.recover()
    assert storage.get_alert("a-1").status is AlertStatus.NEEDS_REVIEW
    assert "needs review" in notifier.messages[0]
    assert worker.process_next() is False
    assert broker.opened == []


def test_lost_and_restored_broker_connection(worker, broker, notifier):
    worker.check_broker()
    broker.fail["connect"] = BrokerError("offline")
    worker.check_broker()
    worker.check_broker()
    assert notifier.messages == ["Broker connection lost: offline"]
    assert worker.broker_connected is False


def test_error_before_sending_fails_without_an_order(process, storage, broker, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "start_order", fail)
    assert process().status is AlertStatus.FAILED
    assert broker.opened == []


def test_error_after_sending_needs_review(process, storage, broker, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "finish_order", fail)
    assert process().status is AlertStatus.NEEDS_REVIEW
    assert len(broker.opened) == 1


def test_unexpected_error_in_the_broker_check_does_not_stop_the_worker(worker, broker):
    worker.check_broker()
    broker.fail["account_info"] = RuntimeError("bug")
    worker.check_broker()
    assert worker.broker_connected is False
