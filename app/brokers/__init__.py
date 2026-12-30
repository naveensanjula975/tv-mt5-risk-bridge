"""Broker selection."""

from app.brokers.base import Broker
from app.brokers.dry_run import DEFAULT_SYMBOLS, DryRunBroker
from app.config import Settings
from app.storage import Storage


def build_broker(settings: Settings, storage: Storage) -> Broker:
    """Create the configured broker. Dry-run symbols are registered under their mapped names."""
    if settings.broker == "mt5":
        raise NotImplementedError("the MT5 broker is not available yet")
    specs = DEFAULT_SYMBOLS | settings.dry_run_symbols
    symbols = {settings.broker_symbol(name): spec for name, spec in specs.items()}
    return DryRunBroker(storage, settings.dry_run_balance, symbols)
