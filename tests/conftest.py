"""Shared fixtures. Nothing here touches the network or a real .env file."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.config import Settings

SECRET = "test-webhook-secret-0123456789"
TOKEN = "test-admin-token-0123456789"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


class Clock:
    """A clock that tests move by hand."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_settings(tmp_path: Path) -> Callable[..., Settings]:
    def build(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "webhook_secret": SECRET,
            "admin_token": TOKEN,
            "database_path": tmp_path / "bridge.db",
        }
        return Settings(_env_file=None, **(values | overrides))

    return build


@pytest.fixture
def settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings()


class RecordingNotifier:
    """Keeps messages so tests can check them."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def notify(self, text: str) -> None:
        self.messages.append(text)

    def close(self) -> None:
        pass


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


def alert_body(clock: Clock, alert_id: str = "a-1", **changes: object) -> dict[str, object]:
    """A valid buy alert as TradingView would send it. Pass None to leave a field out."""
    body: dict[str, object] = {
        "secret": SECRET,
        "alert_id": alert_id,
        "timestamp": clock().isoformat(),
        "symbol": "XAUUSD",
        "action": "buy",
        "stop_loss": 1990,
        "take_profit": 2030,
        "risk_percent": 1,
        "strategy": "demo",
        "price": 2000,
    }
    return {key: value for key, value in (body | changes).items() if value is not None}
