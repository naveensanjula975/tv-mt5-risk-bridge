import json
import logging
import time
from threading import Event

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import AlertStatus
from app.notifier import QUEUE_SIZE, NullNotifier, TelegramNotifier, build_notifier
from tests.conftest import alert_body
from tests.test_api import finished

BOT_TOKEN = "123456:private-bot-token"


def test_disabled_without_configuration(settings):
    assert isinstance(build_notifier(settings), NullNotifier)


def test_enabled_by_configuration(make_settings):
    settings = make_settings(telegram_bot_token=BOT_TOKEN, telegram_chat_id="42")
    notifier = build_notifier(settings)
    assert isinstance(notifier, TelegramNotifier)
    notifier.close()


def test_messages_are_sent_in_order():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(200, json={"ok": True})

    notifier = TelegramNotifier(BOT_TOKEN, "42", httpx2.MockTransport(handler))
    notifier.notify("one")
    notifier.notify("two")
    notifier.close()
    assert str(requests[0].url) == f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    assert [json.loads(r.content) for r in requests] == [
        {"chat_id": "42", "text": "one"},
        {"chat_id": "42", "text": "two"},
    ]


@pytest.mark.parametrize("failure", ["exception", "status"])
def test_failure_is_logged_without_the_token_and_later_messages_still_go_out(caplog, failure):
    caplog.set_level(logging.DEBUG, logger="app")
    calls = []

    def handler(request):
        calls.append(request)
        if failure == "exception":
            raise httpx2.ConnectError(f"cannot reach {request.url}")
        return httpx2.Response(500)

    notifier = TelegramNotifier(BOT_TOKEN, "42", httpx2.MockTransport(handler))
    notifier.notify("one")
    notifier.notify("two")
    notifier.close()
    assert len(calls) == 2
    assert "Telegram" in caplog.text
    assert BOT_TOKEN not in caplog.text


def test_hanging_telegram_does_not_block_callers_or_trades(settings, clock):
    release = Event()

    def handler(request):
        release.wait(10)
        return httpx2.Response(200)

    notifier = TelegramNotifier(BOT_TOKEN, "42", httpx2.MockTransport(handler))
    try:
        started = time.monotonic()
        for number in range(QUEUE_SIZE * 2):
            notifier.notify(str(number))
        assert time.monotonic() - started < 1

        app = create_app(settings, notifier=notifier, clock=clock)
        with TestClient(app) as client:
            client.post("/webhook", json=alert_body(clock))
            assert finished(client, "a-1").status is AlertStatus.EXECUTED
            release.set()
    finally:
        release.set()
        notifier.close()
