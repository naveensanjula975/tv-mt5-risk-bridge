"""Text checks on the Pine script. Only TradingView can compile and run it."""

import re
from pathlib import Path

from app.models import Alert

SOURCE = (Path(__file__).parent.parent / "pine" / "ema_cross_atr_demo.pine").read_text()


def test_is_version_6_and_labelled_as_a_demo():
    assert SOURCE.startswith("//@version=6\n")
    assert "NOT A PROFITABLE STRATEGY" in SOURCE


def test_secret_is_blank_and_has_a_warning():
    assert 'input.string("", "Webhook secret"' in SOURCE
    assert "never publish" in SOURCE


def test_alerts_fire_only_on_confirmed_bars():
    assert SOURCE.count("alert(message") == 1
    assert "alert(message, alert.freq_once_per_bar_close)" in SOURCE
    assert "barstate.isconfirmed" in SOURCE


def test_message_uses_exactly_the_fields_the_bridge_accepts():
    assert set(re.findall(r'"(\w+)":', SOURCE)) == set(Alert.model_fields)
