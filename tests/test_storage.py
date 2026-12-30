from decimal import Decimal as D

import pytest

from app.models import Alert, AlertStatus
from app.risk import EquityState
from app.storage import DuplicateAlertError, Storage
from tests.conftest import NOW


@pytest.fixture
def path(tmp_path):
    return tmp_path / "nested" / "test.db"


@pytest.fixture
def storage(path):
    store = Storage(path)
    yield store
    store.close()


def alert(alert_id="a-1", **changes):
    values = {
        "secret": "never-store-me",
        "alert_id": alert_id,
        "timestamp": NOW.isoformat(),
        "symbol": "EURUSD",
        "action": "buy",
        "stop_loss": D("1.10000"),
        "strategy": "demo",
    }
    return Alert.model_validate(values | changes)


def test_alert_round_trip(storage):
    storage.add_alert(alert())
    stored = storage.get_alert("a-1")
    assert stored.status is AlertStatus.PENDING
    assert stored.alert_time == NOW
    assert str(stored.stop_loss) == "1.10000"


def test_duplicate_alert_id_is_refused(storage):
    storage.add_alert(alert())
    with pytest.raises(DuplicateAlertError):
        storage.add_alert(alert(symbol="GBPUSD"))


def test_secret_is_not_written_to_disk(storage, path):
    storage.add_alert(alert())
    storage.close()
    for file in path.parent.iterdir():
        assert b"never-store-me" not in file.read_bytes()


def test_alerts_are_claimed_once_in_order(storage):
    storage.add_alert(alert("a-1"))
    storage.add_alert(alert("a-2"))
    assert storage.claim_next_alert().alert_id == "a-1"
    assert storage.claim_next_alert().alert_id == "a-2"
    assert storage.claim_next_alert() is None


def test_interrupted_alerts_and_orders_are_flagged(storage):
    storage.add_alert(alert("a-1"))
    storage.add_alert(alert("a-2"))
    row = storage.claim_next_alert()
    storage.start_order(row.id, "open", "EURUSD", "buy", D("0.1"))
    assert [a.alert_id for a in storage.flag_interrupted_alerts("restart")] == ["a-1"]
    assert storage.get_alert("a-1").status is AlertStatus.NEEDS_REVIEW
    assert storage.get_alert("a-2").status is AlertStatus.PENDING
    assert storage.list_orders()[0]["status"] == "unknown"


def test_kill_switch_survives_a_restart(storage, path):
    assert storage.kill_switch_on() is False
    storage.set_kill_switch(True)
    storage.close()
    reopened = Storage(path)
    assert reopened.kill_switch_on() is True
    reopened.set_kill_switch(False)
    assert reopened.kill_switch_on() is False
    reopened.close()


def test_corrupt_kill_switch_value_counts_as_on(storage):
    storage.set_state("kill_switch", "garbage")
    assert storage.kill_switch_on() is True


def test_equity_is_kept_per_account(storage):
    state = EquityState(NOW.date(), D("100.50"), D(200))
    storage.set_equity("one", state)
    assert storage.get_equity("one") == state
    assert storage.get_equity("two") is None
