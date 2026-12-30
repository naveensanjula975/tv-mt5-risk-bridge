"""API tests against the real application, including the worker thread and dry-run broker."""

import json
import logging
import sqlite3
import sys
import time
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from app.log import RedactingFormatter
from app.main import create_app
from app.models import AlertStatus
from tests.conftest import SECRET, TOKEN, alert_body

ADMIN = {"Authorization": f"Bearer {TOKEN}"}
UNFINISHED = {AlertStatus.PENDING, AlertStatus.PROCESSING}


@pytest.fixture
def client(settings, notifier, clock):
    with TestClient(create_app(settings, notifier=notifier, clock=clock)) as test_client:
        yield test_client


def storage_of(client):
    return client.app.state.services.storage


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    pytest.fail("condition was not met in time")


def finished(client, alert_id):
    storage = storage_of(client)
    wait_until(lambda: storage.get_alert(alert_id).status not in UNFINISHED)
    return storage.get_alert(alert_id)


def send(client, body):
    return client.post("/webhook", json=body)


# --- Full path ---


def test_webhook_to_dry_run_order_and_close(client, clock, notifier):
    response = send(client, alert_body(clock))
    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "alert_id": "a-1"}
    assert finished(client, "a-1").status is AlertStatus.EXECUTED

    storage = storage_of(client)
    order = storage.list_orders()[0]
    assert (order["kind"], order["symbol"], order["side"]) == ("open", "XAUUSD", "buy")
    # 1% of 10,000 is 100, and the stop is 10.20 from the ask, so 0.098 rounds down.
    assert D(order["filled_volume"]) == D("0.09")
    assert D(order["price"]) == D("2000.20")

    close = alert_body(clock, "a-2", action="close", stop_loss=None, take_profit=None, price=2010)
    assert send(client, close).status_code == 202
    assert finished(client, "a-2").status is AlertStatus.EXECUTED
    assert [o["kind"] for o in storage.list_orders()] == ["open", "close"]
    assert len(notifier.messages) == 2


def test_dry_run_works_with_a_mapped_symbol(make_settings, clock):
    settings = make_settings(symbol_map={"XAUUSD": "XAUUSD.m"})
    with TestClient(create_app(settings, clock=clock)) as client:
        send(client, alert_body(clock))
        assert finished(client, "a-1").status is AlertStatus.EXECUTED
        assert storage_of(client).list_orders()[0]["symbol"] == "XAUUSD.m"


def test_alerts_are_processed_in_order_and_limits_apply(client, clock):
    for number in range(5):
        assert send(client, alert_body(clock, f"a-{number}")).status_code == 202
    results = [finished(client, f"a-{number}").status for number in range(5)]
    assert results == [AlertStatus.EXECUTED] + [AlertStatus.REJECTED] * 4


# --- Refused requests ---


@pytest.mark.parametrize("secret", [None, "", "wrong", 123, ["x"], SECRET + "x", "\ud800", "é"])
def test_wrong_secret(client, clock, secret):
    body = json.dumps(alert_body(clock, secret=secret))
    response = client.post("/webhook", content=body)
    assert response.status_code == 401
    assert storage_of(client).get_alert("a-1") is None


def test_wrong_secret_reveals_nothing_about_the_format(client):
    response = client.post("/webhook", json={"secret": "wrong", "unexpected": 1})
    assert response.status_code == 401
    assert "unexpected" not in response.text


def test_duplicate_alert(client, clock):
    assert send(client, alert_body(clock)).status_code == 202
    assert send(client, alert_body(clock)).status_code == 409
    finished(client, "a-1")
    assert len(storage_of(client).list_orders()) == 1


@pytest.mark.parametrize(("offset", "status"), [(-61, 422), (-59, 202), (9, 202), (11, 422)])
def test_alert_age(client, clock, offset, status):
    body = alert_body(clock)
    clock.advance(seconds=-offset)
    assert send(client, body).status_code == status


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[1]",
        b"\xff\xfe",
        b'{"stop_loss": NaN}',
        b"[" * 10_000,
    ],
)
def test_malformed_body(client, body):
    assert client.post("/webhook", content=body).status_code == 400


def test_oversized_body(client):
    assert client.post("/webhook", content=b"x" * 20_000).status_code == 413


def test_invalid_fields_are_named_saved_and_do_not_leak_the_secret(client, clock):
    response = send(client, alert_body(clock, action="hold", stop_loss="1e999999"))
    assert response.status_code == 422
    assert "action" in response.text
    assert "stop_loss" in response.text
    assert SECRET not in response.text
    events = [e["message"] for e in storage_of(client).list_events()]
    assert any("a-1 rejected" in message for message in events)


def test_plain_text_content_type_is_accepted(client, clock):
    response = client.post(
        "/webhook",
        content=json.dumps(alert_body(clock)),
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    assert response.status_code == 202


def test_storage_failure_asks_tradingview_to_retry(client, clock, monkeypatch):
    def fail(_):
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(storage_of(client), "add_alert", fail)
    assert send(client, alert_body(clock)).status_code == 503


# --- Kill switch and health ---


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}]
)
def test_kill_switch_needs_the_admin_token(client, headers):
    response = client.post("/admin/kill-switch", json={"enabled": True}, headers=headers)
    assert response.status_code == 401
    assert client.get("/health").json()["kill_switch"] is False


def test_webhook_secret_does_not_open_the_admin_endpoint(client):
    headers = {"Authorization": f"Bearer {SECRET}"}
    response = client.post("/admin/kill-switch", json={"enabled": True}, headers=headers)
    assert response.status_code == 401


def test_kill_switch_survives_a_restart_and_allows_closes(settings, clock, notifier):
    with TestClient(create_app(settings, notifier=notifier, clock=clock)) as client:
        send(client, alert_body(clock, "open"))
        assert finished(client, "open").status is AlertStatus.EXECUTED
        body = {"enabled": True, "reason": "news"}
        assert client.post("/admin/kill-switch", json=body, headers=ADMIN).status_code == 200
        assert "Kill switch turned ON: news" in notifier.messages

    with TestClient(create_app(settings, notifier=notifier, clock=clock)) as client:
        assert client.get("/health").json()["kill_switch"] is True
        send(client, alert_body(clock, "blocked", symbol="EURUSD", stop_loss=1, price=1.1))
        assert finished(client, "blocked").reason == "kill switch is on"
        send(client, alert_body(clock, "close", action="close"))
        assert finished(client, "close").status is AlertStatus.EXECUTED
        client.post("/admin/kill-switch", json={"enabled": False}, headers=ADMIN)
        assert client.get("/health").json()["kill_switch"] is False


def test_health(client):
    wait_until(lambda: client.get("/health").json()["broker_connected"])
    assert client.get("/health").json() == {
        "status": "ok",
        "mode": "dry_run",
        "broker_connected": True,
        "kill_switch": False,
    }


def test_health_and_webhook_when_the_worker_has_stopped(client, clock):
    client.app.state.services.worker.stop()
    assert client.get("/health").json()["status"] == "degraded"
    assert send(client, alert_body(clock)).status_code == 503


def test_api_docs_are_not_public(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


# --- Logs ---


def test_secrets_are_not_logged(client, clock, caplog):
    caplog.set_level(logging.DEBUG)
    send(client, alert_body(clock))
    send(client, alert_body(clock, "a-2", action="hold"))
    send(client, alert_body(clock, "a-3", secret="a-wrong-guess-of-the-secret"))
    client.post("/admin/kill-switch", json={"enabled": True}, headers=ADMIN)
    finished(client, "a-1")
    assert "wrong or missing secret" in caplog.text
    assert "Kill switch turned ON" in caplog.text
    for private in (SECRET, TOKEN, "a-wrong-guess-of-the-secret"):
        assert private not in caplog.text


def test_formatter_redacts_messages_and_tracebacks():
    formatter = RedactingFormatter(["hunter2-hunter2"])
    try:
        raise ValueError("login failed for hunter2-hunter2")
    except ValueError:
        record = logging.getLogger("t").makeRecord(
            "t",
            logging.ERROR,
            "f",
            1,
            "token %s",
            ("hunter2-hunter2",),
            sys.exc_info(),
        )
    text = formatter.format(record)
    assert "hunter2" not in text
    assert "token [redacted]" in text
    assert "ValueError: login failed for [redacted]" in text
