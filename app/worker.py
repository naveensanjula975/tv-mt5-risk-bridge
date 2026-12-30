"""The single background worker. It is the only code that talks to the broker.

Alerts are read from SQLite one at a time, so two orders can never run in parallel. An order
is never retried: if its outcome is unclear, the alert is marked for review instead.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

from app.brokers.base import Broker, BrokerError
from app.config import Settings
from app.models import (
    AccountInfo,
    Action,
    AlertStatus,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Side,
    StoredAlert,
)
from app.notifier import Notifier
from app.risk import Decision, EntryRequest, EquityState, RiskLimits, evaluate_entry, roll_equity
from app.storage import Storage

logger = logging.getLogger(__name__)

ENTRY_STATUS = {
    OrderStatus.FILLED: AlertStatus.EXECUTED,
    OrderStatus.PARTIAL: AlertStatus.EXECUTED,
    OrderStatus.REJECTED: AlertStatus.FAILED,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TradeWorker:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        broker: Broker,
        notifier: Notifier,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._broker = broker
        self._notifier = notifier
        self._clock = clock
        self._limits = RiskLimits(
            default_risk_percent=settings.default_risk_percent,
            max_risk_percent=settings.max_risk_percent,
            max_daily_loss_percent=settings.max_daily_loss_percent,
            max_drawdown_percent=settings.max_drawdown_percent,
            max_open_trades=settings.max_open_trades,
            max_trades_per_symbol=settings.max_trades_per_symbol,
        )
        self._wake = Event()
        self._stop = Event()
        self._thread = Thread(target=self._run, name="trade-worker", daemon=True)
        self._broker_connected = False
        self._order_in_flight = False

    # --- Called from other threads ---

    @property
    def broker_connected(self) -> bool:
        """The result of the most recent broker check."""
        return self._broker_connected and self.alive

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 15) -> bool:
        """Finish the current alert and stop. Returns False if it is still busy."""
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)
        return not self.alive

    def wake(self) -> None:
        self._wake.set()

    # --- Worker thread ---

    def _run(self) -> None:
        try:
            self.recover()
        except Exception:
            logger.exception("Could not check for interrupted alerts")
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.check_broker()
                while not self._stop.is_set() and self.process_next():
                    pass
            except Exception:
                logger.exception("Worker loop error")
            self._wake.wait(self._settings.equity_snapshot_seconds)
        self._broker.disconnect()

    def recover(self) -> None:
        """Flag alerts that a crash interrupted. Their orders may or may not exist."""
        reason = "interrupted by a restart: check the broker for an order before acting"
        for alert in self._storage.flag_interrupted_alerts(reason):
            self._report("error", f"{_describe(alert)} needs review: {reason}")

    def check_broker(self) -> None:
        """Refresh the connection state and the equity reference points."""
        was_connected = self._broker_connected
        try:
            self._broker.connect()
            self._track_equity(self._broker.account_info())
            self._broker_connected = True
        except BrokerError as exc:
            self._broker_connected = False
            if was_connected:
                self._report("error", f"Broker connection lost: {exc}")
            else:
                logger.warning("Broker is not available: %s", exc)
        except Exception:
            # Keep going: queued alerts, above all close alerts, must still be processed.
            self._broker_connected = False
            logger.exception("The broker check failed")

    def process_next(self) -> bool:
        """Process the oldest pending alert. Returns False when there is none."""
        alert = self._storage.claim_next_alert()
        if alert is None:
            return False
        self._order_in_flight = False
        try:
            if alert.action is Action.CLOSE:
                status, reason = self._process_close(alert)
            else:
                status, reason = self._process_entry(alert)
        except Exception as exc:
            logger.exception("Processing alert %s failed", alert.alert_id)
            reason = f"internal error: {type(exc).__name__}"
            status = AlertStatus.NEEDS_REVIEW if self._order_in_flight else AlertStatus.FAILED
        self._storage.finish_alert(alert.id, status, reason)
        level = "info" if status in (AlertStatus.EXECUTED, AlertStatus.SKIPPED) else "warning"
        self._report(level, f"{_describe(alert)} {status.value.replace('_', ' ')}: {reason}")
        return True

    def _process_entry(self, alert: StoredAlert) -> tuple[AlertStatus, str]:
        symbol = self._settings.broker_symbol(alert.symbol)
        side = Side(alert.action.value)
        decision = self._decide(alert, symbol, side)
        # The kill switch may have been turned on while the checks were running.
        if decision.approved and self._storage.kill_switch_on():
            decision = Decision(approved=False, reason="kill switch is on")
        self._storage.add_decision(alert.id, decision.approved, decision.reason, decision.details)
        if not decision.approved or decision.volume is None or decision.stop_loss is None:
            return AlertStatus.REJECTED, decision.reason

        request = OrderRequest(
            symbol=symbol,
            side=side,
            volume=decision.volume,
            stop_loss=decision.stop_loss,
            take_profit=decision.take_profit,
            comment=f"tvbridge-{alert.id}",
        )
        order_id = self._storage.start_order(
            alert.id,
            "open",
            symbol,
            side.value,
            request.volume,
            request.stop_loss,
            request.take_profit,
        )
        result = self._send(order_id, lambda: self._broker.open_position(request))
        status = ENTRY_STATUS.get(result.status, AlertStatus.NEEDS_REVIEW)
        if status is AlertStatus.EXECUTED:
            price = "market price" if result.price is None else result.price
            return status, f"{result.volume} lots at {price}: {result.message}"
        return status, result.message

    def _decide(self, alert: StoredAlert, symbol: str, side: Side) -> Decision:
        max_age = timedelta(seconds=self._settings.alert_max_age_seconds)
        if self._clock() - alert.alert_time > max_age:
            return Decision(approved=False, reason="alert expired before it could be processed")
        try:
            self._broker.connect()
            if alert.price is not None:
                self._broker.observe_price(symbol, alert.price)
            if self._storage.kill_switch_on():
                return Decision(approved=False, reason="kill switch is on")
            account = self._broker.account_info()
            return evaluate_entry(
                EntryRequest(side, alert.stop_loss, alert.take_profit, alert.risk_percent),
                account=account,
                symbol=self._broker.symbol_info(symbol),
                positions=self._broker.open_positions(),
                equity_state=self._track_equity(account),
                limits=self._limits,
                kill_switch=False,
            )
        except BrokerError as exc:
            return Decision(approved=False, reason=f"broker error: {exc}")
        except Exception as exc:
            logger.exception("Could not collect the data for the risk checks")
            return Decision(approved=False, reason=f"risk check error: {type(exc).__name__}")

    def _process_close(self, alert: StoredAlert) -> tuple[AlertStatus, str]:
        """Close every position we opened on the symbol. The kill switch does not apply."""
        symbol = self._settings.broker_symbol(alert.symbol)
        try:
            self._broker.connect()
            if alert.price is not None:
                self._broker.observe_price(symbol, alert.price)
            positions = [
                p for p in self._broker.open_positions() if p.managed and p.symbol == symbol
            ]
        except BrokerError as exc:
            reason = f"broker error, positions may still be open: {exc}"
            self._storage.add_decision(alert.id, False, reason)
            return AlertStatus.FAILED, reason
        if not positions:
            reason = f"no open position on {symbol}"
            self._storage.add_decision(alert.id, False, reason)
            return AlertStatus.SKIPPED, reason

        self._storage.add_decision(alert.id, True, f"closing {len(positions)} position(s)")
        results: list[OrderResult] = []
        for position in positions:
            order_id = self._storage.start_order(
                alert.id, "close", symbol, position.side.value, position.volume
            )
            results.append(self._send(order_id, lambda p=position: self._broker.close_position(p)))

        problems = [r for r in results if r.status is not OrderStatus.FILLED]
        if not problems:
            return AlertStatus.EXECUTED, f"closed {len(results)} position(s) on {symbol}"
        reason = f"{len(problems)} of {len(results)} position(s) not fully closed: " + "; ".join(
            f"#{r.ticket or '?'} {r.message}" for r in problems
        )
        if all(r.status is OrderStatus.REJECTED for r in problems):
            return AlertStatus.FAILED, reason
        return AlertStatus.NEEDS_REVIEW, reason

    def _send(self, order_id: int, send: Callable[[], OrderResult]) -> OrderResult:
        """Send one order and record the outcome. Any surprise counts as an unknown outcome."""
        self._order_in_flight = True
        try:
            result = send()
        except BrokerError as exc:
            result = OrderResult(status=OrderStatus.REJECTED, message=str(exc))
        except Exception as exc:
            logger.exception("Order %s raised an unexpected error", order_id)
            result = OrderResult(
                status=OrderStatus.UNKNOWN,
                message=f"unexpected {type(exc).__name__}: check the broker for this order",
            )
        self._storage.finish_order(order_id, result)
        return result

    def _track_equity(self, account: AccountInfo) -> EquityState | None:
        previous = self._storage.get_equity(account.account_id)
        if account.equity <= 0:
            return previous
        state = roll_equity(previous, account.equity, self._clock(), self._settings.reset_zone)
        if state != previous:
            self._storage.set_equity(account.account_id, state)
        return state

    def _report(self, level: str, message: str) -> None:
        logger.log(logging.getLevelNamesMapping()[level.upper()], message)
        try:
            self._storage.add_event(level, "worker", message)
        except Exception:
            logger.exception("Could not save an event")
        self._notifier.notify(message)


def _describe(alert: StoredAlert) -> str:
    return f"{alert.action.value.upper()} {alert.symbol} ({alert.alert_id})"
