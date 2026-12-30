from datetime import UTC, date, datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from app.models import AccountInfo, Position, Side, SymbolInfo
from app.risk import EntryRequest, EquityState, RiskLimits, calculate_volume, evaluate_entry
from app.risk import roll_equity as roll

LIMITS = RiskLimits(D("0.5"), D(1), D(3), D(10), max_open_trades=3, max_trades_per_symbol=1)
GOLD = SymbolInfo(
    name="XAUUSD",
    tick_size=D("0.01"),
    tick_value=D(1),
    volume_min=D("0.01"),
    volume_max=D(50),
    volume_step=D("0.01"),
    bid=D("2000.00"),
    ask=D("2000.20"),
)


def account(equity="10000", hedging=True):
    return AccountInfo(
        account_id="t",
        balance=D(10000),
        equity=D(equity),
        currency="USD",
        is_demo=True,
        hedging=hedging,
    )


def position(symbol="EURUSD", managed=True):
    return Position(
        ticket=1, symbol=symbol, side=Side.BUY, volume=D(1), price_open=D(1), managed=managed
    )


def evaluate(request=None, **overrides):
    values = {
        "account": account(),
        "symbol": GOLD,
        "positions": [],
        "equity_state": EquityState(date(2026, 1, 15), D(10000), D(10000)),
        "limits": LIMITS,
        "kill_switch": False,
    }
    return evaluate_entry(request or EntryRequest(Side.BUY, D(1990)), **(values | overrides))


# --- Lot size ---


def test_volume_uses_equity_risk_and_stop_distance():
    # 1% of 10,000 is 100. A 10.00 stop is 1,000 ticks worth 1 each, so 1 lot loses 1,000.
    assert calculate_volume(D(10000), D(1), D(10), GOLD) == D("0.10")


@pytest.mark.parametrize(
    ("equity", "step", "expected"),
    [
        ("10999", "0.01", "0.10"),
        ("19999", "0.1", "0.1"),
        ("999", "0.01", "0.00"),
        ("29000", "0.03", "0.27"),
    ],
)
def test_volume_is_rounded_down_to_the_step(equity, step, expected):
    symbol = GOLD.model_copy(update={"volume_step": D(step)})
    assert calculate_volume(D(equity), D(1), D(10), symbol) == D(expected)


def test_volume_never_risks_more_than_requested():
    for equity in range(1000, 50000, 777):
        volume = calculate_volume(D(equity), D(1), D("7.31"), GOLD)
        assert volume * D(731) <= D(equity) / 100


def test_volume_is_limited_by_the_maximum_lot():
    symbol = GOLD.model_copy(update={"volume_max": D("0.05")})
    assert calculate_volume(D(10000), D(1), D(10), symbol) == D("0.05")


def test_volume_below_minimum_is_rejected_not_rounded_up():
    symbol = GOLD.model_copy(update={"volume_min": D("0.10")})
    decision = evaluate(symbol=symbol)
    assert not decision.approved
    assert "below the minimum lot" in decision.reason
    assert decision.volume is None


def test_buy_is_sized_from_the_ask():
    decision = evaluate(EntryRequest(Side.BUY, D(1990), risk_percent=D(1)))
    assert decision.approved
    assert decision.details["stop_distance"] == "10.20"
    assert decision.volume == D("0.09")


def test_sell_is_sized_from_the_bid():
    decision = evaluate(EntryRequest(Side.SELL, D(2010), D(1980), D(1)))
    assert decision.approved
    assert decision.volume == D("0.10")
    assert decision.take_profit == D(1980)


# --- Risk percent ---


def test_default_risk_is_used_when_the_alert_has_none():
    assert evaluate().details["risk_percent"] == "0.5"


def test_risk_percent_is_capped():
    decision = evaluate(EntryRequest(Side.BUY, D(1990), risk_percent=D(50)))
    assert decision.details["risk_percent"] == "1"
    assert "capped from 50%" in decision.reason


# --- Stops ---


@pytest.mark.parametrize(
    ("side", "stop", "target", "reason"),
    [
        (Side.BUY, None, None, "stop loss is missing"),
        (Side.BUY, D(2010), None, "must be below"),
        (Side.BUY, D(2000), None, "must be below"),
        (Side.BUY, D("2000.10"), None, "must be below"),
        (Side.SELL, D(1990), None, "must be above"),
        (Side.SELL, D("2000.20"), None, "must be above"),
        (Side.BUY, D(1990), D(1995), "take profit"),
        (Side.SELL, D(2010), D(2005), "take profit"),
        (Side.BUY, D("0.001"), None, "must be below"),
    ],
)
def test_wrong_stops_are_rejected(side, stop, target, reason):
    decision = evaluate(EntryRequest(side, stop, target))
    assert not decision.approved
    assert reason in decision.reason


def test_stop_inside_the_broker_minimum_distance_is_rejected():
    symbol = GOLD.model_copy(update={"min_stop_distance": D(5)})
    assert "too close" in evaluate(EntryRequest(Side.BUY, D(1996)), symbol=symbol).reason
    request = EntryRequest(Side.BUY, D(1990), D(2002))
    assert "take profit is too close" in evaluate(request, symbol=symbol).reason


def test_stop_is_snapped_to_the_price_grid():
    assert evaluate(EntryRequest(Side.BUY, D("1990.004"))).stop_loss == D("1990.00")


def test_direction_disabled_by_the_broker():
    symbol = GOLD.model_copy(update={"can_buy": False})
    assert "not allowed" in evaluate(symbol=symbol).reason


# --- Account limits ---


def test_daily_loss_includes_open_loss():
    # Balance is still 10,000. Only equity has fallen, because of an open position.
    assert "daily loss limit" in evaluate(account=account("9700")).reason
    assert evaluate(account=account("9701")).approved


def test_total_drawdown_from_the_peak():
    state = EquityState(date(2026, 1, 15), D(9000), D(10000))
    assert "drawdown limit" in evaluate(account=account("9000"), equity_state=state).reason
    assert evaluate(account=account("9001"), equity_state=state).approved


def test_maximum_open_trades():
    positions = [position("A"), position("B"), position("C")]
    assert "maximum open trades" in evaluate(positions=positions).reason
    assert evaluate(positions=positions[:2]).approved


def test_maximum_trades_per_symbol():
    assert "maximum trades for XAUUSD" in evaluate(positions=[position("XAUUSD")]).reason


def test_positions_opened_by_others_do_not_count_on_a_hedging_account():
    assert evaluate(positions=[position("XAUUSD", managed=False)] * 5).approved


def test_netting_account_rejects_a_second_position_on_the_symbol():
    decision = evaluate(
        account=account(hedging=False), positions=[position("XAUUSD", managed=False)]
    )
    assert "netting account" in decision.reason


# --- Fail closed ---


def test_kill_switch_blocks_new_trades():
    assert evaluate(kill_switch=True).reason == "kill switch is on"


@pytest.mark.parametrize(
    "missing", ["account", "symbol", "positions", "equity_state", "kill_switch"]
)
def test_missing_data_is_rejected(missing):
    decision = evaluate(**{missing: None})
    assert not decision.approved
    assert "unavailable" in decision.reason


def test_missing_price_is_rejected():
    symbol = GOLD.model_copy(update={"ask": None})
    assert "no current price" in evaluate(symbol=symbol).reason


def test_zero_equity_is_rejected():
    assert "not positive" in evaluate(account=account("0")).reason


def test_unexpected_error_is_rejected():
    broken = GOLD.model_copy(update={"tick_size": D(0)})
    decision = evaluate(symbol=broken)
    assert not decision.approved
    assert "risk check error" in decision.reason


# --- Daily reset ---


def test_first_reading_sets_all_reference_points():
    state = roll(None, D(100), datetime(2026, 1, 15, tzinfo=UTC), ZoneInfo("UTC"))
    assert state == EquityState(date(2026, 1, 15), D(100), D(100))


def test_same_day_keeps_the_start_and_raises_the_peak():
    state = EquityState(date(2026, 1, 15), D(100), D(100))
    now = datetime(2026, 1, 15, 23, 59, tzinfo=UTC)
    assert roll(state, D(120), now, ZoneInfo("UTC")) == EquityState(state.day, D(100), D(120))


def test_new_day_resets_the_start_but_not_the_peak():
    state = EquityState(date(2026, 1, 15), D(100), D(130))
    now = datetime(2026, 1, 16, 0, 0, tzinfo=UTC)
    assert roll(state, D(90), now, ZoneInfo("UTC")) == EquityState(date(2026, 1, 16), D(90), D(130))


def test_reset_follows_the_configured_time_zone():
    # 22:30 UTC is still 15 January in London but already 16 January in Athens.
    now = datetime(2026, 1, 15, 22, 30, tzinfo=UTC)
    state = EquityState(date(2026, 1, 15), D(100), D(100))
    assert roll(state, D(90), now, ZoneInfo("Europe/London")).day_start_equity == D(100)
    assert roll(state, D(90), now, ZoneInfo("Europe/Athens")).day_start_equity == D(90)


def test_reset_follows_daylight_saving_time():
    # In July London is UTC+1, so its midnight is 23:00 UTC.
    now = datetime(2026, 7, 15, 23, 0, tzinfo=UTC)
    state = EquityState(date(2026, 7, 15), D(100), D(100))
    assert roll(state, D(90), now, ZoneInfo("Europe/London")).day == date(2026, 7, 16)
