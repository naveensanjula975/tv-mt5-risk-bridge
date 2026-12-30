from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.models import Alert

BASE = {
    "secret": "s",
    "alert_id": "a-1",
    "timestamp": "2026-01-15T12:00:00Z",
    "symbol": "xauusd",
    "action": "buy",
    "stop_loss": Decimal("1990.5"),
    "strategy": "demo",
}


def test_valid_alert():
    alert = Alert.model_validate(BASE)
    assert alert.symbol == "XAUUSD"
    assert alert.timestamp == datetime(2026, 1, 15, 12, tzinfo=UTC)
    assert alert.stop_loss == Decimal("1990.5")


def test_offset_timestamp_is_converted_to_utc():
    alert = Alert.model_validate(BASE | {"timestamp": "2026-01-15T17:30:00+05:30"})
    assert alert.timestamp == datetime(2026, 1, 15, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    "change",
    [
        {"timestamp": "2026-01-15T12:00:00"},
        {"timestamp": 1768478400},
        {"timestamp": "1768478400"},
        {"timestamp": "yesterday"},
        {"action": "hold"},
        {"alert_id": "  "},
        {"alert_id": "x" * 129},
        {"symbol": ""},
        {"stop_loss": Decimal(-1)},
        {"stop_loss": Decimal("NaN")},
        {"stop_loss": Decimal("Infinity")},
        {"risk_percent": 0},
        {"stoploss": 1},
    ],
)
def test_invalid_alert(change):
    with pytest.raises(ValidationError):
        Alert.model_validate(BASE | change)


def test_secret_is_hidden_in_repr():
    alert = Alert.model_validate(BASE | {"secret": "very-private"})
    assert "very-private" not in repr(alert)
