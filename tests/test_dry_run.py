from decimal import Decimal as D

import pytest

from app.brokers.base import BrokerError
from app.brokers.dry_run import DEFAULT_SYMBOLS, DryRunBroker
from app.models import OrderRequest, OrderStatus, Side
from app.storage import Storage


@pytest.fixture
def store():
    storage = Storage(":memory:")
    yield storage
    storage.close()


@pytest.fixture
def broker(store):
    return DryRunBroker(store, D(10000), DEFAULT_SYMBOLS)


def order(side=Side.BUY, stop="1990", target=None, volume="0.10"):
    return OrderRequest(
        symbol="XAUUSD",
        side=side,
        volume=D(volume),
        stop_loss=D(stop),
        take_profit=D(target) if target else None,
    )


def test_starts_with_the_configured_balance(broker):
    account = broker.account_info()
    assert (account.balance, account.equity) == (D(10000), D(10000))
    assert account.is_demo


def test_unknown_symbol_and_missing_price_are_errors(broker):
    with pytest.raises(BrokerError, match="unknown dry-run symbol"):
        broker.symbol_info("NOPE")
    with pytest.raises(BrokerError, match="no price"):
        broker.symbol_info("XAUUSD")


def test_buy_fills_at_the_ask_and_starts_with_the_spread_as_a_loss(broker):
    broker.observe_price("XAUUSD", D(2000))
    result = broker.open_position(order())
    assert result.status is OrderStatus.FILLED
    assert result.price == D("2000.20")
    assert broker.account_info().equity == D(9998)
    assert broker.account_info().balance == D(10000)


@pytest.mark.parametrize(
    ("side", "stop", "price", "balance"),
    [
        (Side.BUY, "1900", "2010.20", "10100"),
        (Side.BUY, "1900", "1990.20", "9900"),
        (Side.SELL, "2100", "1989.80", "10100"),
        (Side.SELL, "2100", "2009.80", "9900"),
    ],
)
def test_close_moves_profit_into_the_balance(broker, side, stop, price, balance):
    broker.observe_price("XAUUSD", D(2000))
    broker.open_position(order(side, stop))
    broker.observe_price("XAUUSD", D(price))
    assert broker.close_position(broker.open_positions()[0]).status is OrderStatus.FILLED
    assert broker.account_info().balance == D(balance)
    assert broker.open_positions() == []


def test_closing_twice_is_rejected(broker):
    broker.observe_price("XAUUSD", D(2000))
    broker.open_position(order())
    position = broker.open_positions()[0]
    broker.close_position(position)
    assert broker.close_position(position).status is OrderStatus.REJECTED


def test_stop_and_target_close_the_position_at_their_own_price(broker):
    broker.observe_price("XAUUSD", D(2000))
    broker.open_position(order(stop="1990"))
    broker.observe_price("XAUUSD", D(1980))
    assert broker.open_positions() == []
    assert broker.account_info().balance == D(9898)

    broker.open_position(order(Side.SELL, "2000", "1970"))
    broker.observe_price("XAUUSD", D(1960))
    assert broker.open_positions() == []
    assert broker.account_info().balance == D(9998)


def test_state_survives_a_restart(store, broker):
    broker.observe_price("XAUUSD", D(2000))
    broker.open_position(order())
    restarted = DryRunBroker(store, D(5), DEFAULT_SYMBOLS)
    assert restarted.open_positions() == broker.open_positions()
    assert restarted.account_info() == broker.account_info()
    assert restarted.open_position(order()).ticket == 2
