from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from tests.conftest import SECRET, TOKEN


def test_defaults_are_safe(settings):
    assert settings.broker == "dry_run"
    assert settings.allow_live_trading is False


def test_secrets_are_required():
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"webhook_secret": "short"},
        {"admin_token": SECRET},
        {"default_risk_percent": "2", "max_risk_percent": "1"},
        {"max_daily_loss_percent": "0"},
        {"daily_reset_timezone": "Mars/Olympus"},
        {"daily_reset_timezone": "../etc/passwd"},
        {"telegram_bot_token": "123:abc"},
        {"mt5_login": 1},
        {"broker": "other"},
    ],
)
def test_unsafe_values_stop_startup(make_settings, overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_validation_errors_do_not_show_secrets(make_settings):
    with pytest.raises(ValidationError) as caught:
        make_settings(admin_token=SECRET)
    assert SECRET not in str(caught.value)


def test_symbol_mapping(make_settings):
    settings = make_settings(symbol_map={"xauusd": "XAUUSD.m"})
    assert settings.broker_symbol("XAUUSD") == "XAUUSD.m"
    assert settings.broker_symbol("EURUSD") == "EURUSD"


def test_example_file_loads_once_secrets_are_filled_in(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    example = Path(__file__).parent.parent / ".env.example"
    settings = Settings(_env_file=example)
    assert settings.symbol_map == {"XAUUSD": "XAUUSD.m"}
    assert settings.mt5_login is None


def test_example_file_lists_every_setting():
    text = (Path(__file__).parent.parent / ".env.example").read_text()
    names = {line.split("=")[0] for line in text.splitlines() if "=" in line and line[0] != "#"}
    assert names == {name.upper() for name in Settings.model_fields}
