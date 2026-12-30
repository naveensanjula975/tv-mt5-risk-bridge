"""Application settings, loaded from environment variables or a local .env file."""

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.models import SymbolInfo

Percent = Annotated[Decimal, Field(gt=0, le=100)]
Secret = Annotated[SecretStr, Field(min_length=16)]


class Settings(BaseSettings):
    """All runtime configuration. Unsafe values stop the application at startup."""

    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )

    # Server and storage
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    database_path: Path = Path("data/bridge.db")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Authentication
    webhook_secret: Secret
    admin_token: Secret

    # Alerts
    alert_max_age_seconds: int = Field(default=60, ge=1)
    alert_max_future_seconds: int = Field(default=10, ge=0)

    # Broker selection
    broker: Literal["dry_run", "mt5"] = "dry_run"
    allow_live_trading: bool = False
    symbol_map: dict[str, str] = Field(default_factory=dict)

    # Risk
    default_risk_percent: Percent = Decimal("0.5")
    max_risk_percent: Percent = Decimal("1.0")
    max_daily_loss_percent: Percent = Decimal("3.0")
    max_drawdown_percent: Percent = Decimal("10.0")
    max_open_trades: int = Field(default=5, ge=1)
    max_trades_per_symbol: int = Field(default=1, ge=1)
    daily_reset_timezone: str = "UTC"
    equity_snapshot_seconds: int = Field(default=30, ge=1)

    # Dry-run broker
    dry_run_balance: Decimal = Field(default=Decimal("10000"), gt=0)
    dry_run_symbols: dict[str, SymbolInfo] = Field(default_factory=dict)

    # MetaTrader 5
    mt5_login: int | None = None
    mt5_password: SecretStr | None = None
    mt5_server: str | None = None
    mt5_path: str | None = None
    mt5_magic: int = Field(default=20260101, gt=0)
    mt5_deviation_points: int = Field(default=20, ge=0)
    mt5_timeout_ms: int = Field(default=10_000, ge=1_000)

    # Telegram
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    @field_validator("symbol_map")
    @classmethod
    def _uppercase_symbol_keys(cls, value: dict[str, str]) -> dict[str, str]:
        return {key.upper(): target for key, target in value.items()}

    @field_validator("daily_reset_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError("must be an IANA time zone, for example Europe/London") from exc
        return value

    @model_validator(mode="after")
    def _check_combinations(self) -> "Settings":
        if self.webhook_secret.get_secret_value() == self.admin_token.get_secret_value():
            raise ValueError("ADMIN_TOKEN must be different from WEBHOOK_SECRET")
        if self.default_risk_percent > self.max_risk_percent:
            raise ValueError("DEFAULT_RISK_PERCENT must not exceed MAX_RISK_PERCENT")
        if (self.telegram_bot_token is None) != (self.telegram_chat_id is None):
            raise ValueError("set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, or neither")
        login_values = (self.mt5_login, self.mt5_password, self.mt5_server)
        if any(v is not None for v in login_values) and any(v is None for v in login_values):
            raise ValueError("set MT5_LOGIN, MT5_PASSWORD and MT5_SERVER together, or none of them")
        return self

    @property
    def reset_zone(self) -> ZoneInfo:
        return ZoneInfo(self.daily_reset_timezone)

    def broker_symbol(self, symbol: str) -> str:
        """Translate a TradingView symbol to the broker's name for it."""
        return self.symbol_map.get(symbol.upper(), symbol)

    def secret_values(self) -> list[str]:
        """Every configured secret, for log redaction."""
        secrets = (
            self.webhook_secret,
            self.admin_token,
            self.mt5_password,
            self.telegram_bot_token,
        )
        return [s.get_secret_value() for s in secrets if s is not None and s.get_secret_value()]
