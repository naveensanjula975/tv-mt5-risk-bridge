"""SQLite storage for alerts, decisions, orders, events and persistent state.

One connection is shared by the web threads and the worker, guarded by a lock. Decimals are
stored as text so no precision is lost.
"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Any

from app.models import Alert, AlertStatus, OrderResult, OrderStatus, StoredAlert
from app.risk import EquityState

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id TEXT NOT NULL UNIQUE,
    received_at TEXT NOT NULL,
    alert_time TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    strategy TEXT NOT NULL,
    stop_loss TEXT,
    take_profit TEXT,
    risk_percent TEXT,
    price TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alerts_by_status ON alerts (status, id);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_row_id INTEGER NOT NULL REFERENCES alerts (id),
    approved INTEGER NOT NULL,
    reason TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_row_id INTEGER NOT NULL REFERENCES alerts (id),
    kind TEXT NOT NULL CHECK (kind IN ('open', 'close')),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    requested_volume TEXT NOT NULL,
    stop_loss TEXT,
    take_profit TEXT,
    status TEXT NOT NULL,
    ticket INTEGER,
    filled_volume TEXT,
    price TEXT,
    retcode INTEGER,
    message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
    account_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    day_start_equity TEXT NOT NULL,
    peak_equity TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

KILL_SWITCH_KEY = "kill_switch"


class DuplicateAlertError(Exception):
    """The alert_id was already accepted before."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _text(value: object | None) -> str | None:
    return None if value is None else str(value)


class Storage:
    def __init__(self, path: Path | str, clock: Callable[[], datetime] = _utc_now) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=2)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            yield self._db

    def _now(self) -> str:
        return self._clock().isoformat()

    def _query(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, parameters).fetchall()

    # --- Alerts ---

    def add_alert(self, alert: Alert) -> int:
        """Save a new alert without its secret. The UNIQUE constraint catches duplicates."""
        now = self._now()
        try:
            with self._transaction() as db:
                cursor = db.execute(
                    "INSERT INTO alerts (alert_id, received_at, alert_time, symbol, action,"
                    " strategy, stop_loss, take_profit, risk_percent, price, status, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        alert.alert_id,
                        now,
                        alert.timestamp.isoformat(),
                        alert.symbol,
                        alert.action.value,
                        alert.strategy,
                        _text(alert.stop_loss),
                        _text(alert.take_profit),
                        _text(alert.risk_percent),
                        _text(alert.price),
                        AlertStatus.PENDING.value,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise DuplicateAlertError(alert.alert_id) from exc
            raise
        return int(cursor.lastrowid or 0)

    def claim_next_alert(self) -> StoredAlert | None:
        """Mark the oldest pending alert as processing and return it."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM alerts WHERE status = ? ORDER BY id LIMIT 1",
                (AlertStatus.PENDING.value,),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE alerts SET status = ?, updated_at = ? WHERE id = ?",
                (AlertStatus.PROCESSING.value, self._now(), row["id"]),
            )
        return StoredAlert.model_validate(dict(row) | {"status": AlertStatus.PROCESSING})

    def finish_alert(self, row_id: int, status: AlertStatus, reason: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE alerts SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
                (status.value, reason, self._now(), row_id),
            )

    def flag_interrupted_alerts(self, reason: str) -> list[StoredAlert]:
        """Find alerts left mid-way by a crash and mark them for review."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT * FROM alerts WHERE status = ? ORDER BY id",
                (AlertStatus.PROCESSING.value,),
            ).fetchall()
            db.execute(
                "UPDATE alerts SET status = ?, reason = ?, updated_at = ? WHERE status = ?",
                (
                    AlertStatus.NEEDS_REVIEW.value,
                    reason,
                    self._now(),
                    AlertStatus.PROCESSING.value,
                ),
            )
            db.execute(
                "UPDATE orders SET status = ?, message = ?, updated_at = ? WHERE status = ?",
                (OrderStatus.UNKNOWN.value, reason, self._now(), OrderStatus.SENDING.value),
            )
        return [StoredAlert.model_validate(dict(row)) for row in rows]

    def get_alert(self, alert_id: str) -> StoredAlert | None:
        rows = self._query("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,))
        return StoredAlert.model_validate(dict(rows[0])) if rows else None

    # --- Decisions and orders ---

    def add_decision(
        self, alert_row_id: int, approved: bool, reason: str, details: dict[str, str] | None = None
    ) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO decisions (alert_row_id, approved, reason, details, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (alert_row_id, int(approved), reason, json.dumps(details or {}), self._now()),
            )

    def start_order(
        self,
        alert_row_id: int,
        kind: str,
        symbol: str,
        side: str,
        volume: Decimal,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
    ) -> int:
        """Record an order before it is sent, so a crash leaves evidence of it."""
        now = self._now()
        with self._transaction() as db:
            cursor = db.execute(
                "INSERT INTO orders (alert_row_id, kind, symbol, side, requested_volume,"
                " stop_loss, take_profit, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    alert_row_id,
                    kind,
                    symbol,
                    side,
                    str(volume),
                    _text(stop_loss),
                    _text(take_profit),
                    OrderStatus.SENDING.value,
                    now,
                    now,
                ),
            )
        return int(cursor.lastrowid or 0)

    def finish_order(self, order_id: int, result: OrderResult) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE orders SET status = ?, ticket = ?, filled_volume = ?, price = ?,"
                " retcode = ?, message = ?, updated_at = ? WHERE id = ?",
                (
                    result.status.value,
                    result.ticket,
                    _text(result.volume),
                    _text(result.price),
                    result.retcode,
                    result.message,
                    self._now(),
                    order_id,
                ),
            )

    def list_decisions(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._query("SELECT * FROM decisions ORDER BY id")]

    def list_orders(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._query("SELECT * FROM orders ORDER BY id")]

    # --- Events ---

    def add_event(self, level: str, source: str, message: str) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO events (level, source, message, created_at) VALUES (?, ?, ?, ?)",
                (level, source, message, self._now()),
            )

    def list_events(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._query("SELECT * FROM events ORDER BY id")]

    # --- Persistent state ---

    def get_state(self, key: str) -> str | None:
        rows = self._query("SELECT value FROM state WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_state(self, key: str, value: str) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, value, self._now()),
            )

    def kill_switch_on(self) -> bool:
        value = self.get_state(KILL_SWITCH_KEY)
        # Any stored value other than "off" counts as on.
        return value is not None and value != "off"

    def set_kill_switch(self, enabled: bool) -> None:
        self.set_state(KILL_SWITCH_KEY, "on" if enabled else "off")

    def get_equity(self, account_id: str) -> EquityState | None:
        rows = self._query("SELECT * FROM equity WHERE account_id = ?", (account_id,))
        if not rows:
            return None
        row = rows[0]
        return EquityState(
            day=date.fromisoformat(row["day"]),
            day_start_equity=Decimal(row["day_start_equity"]),
            peak_equity=Decimal(row["peak_equity"]),
        )

    def set_equity(self, account_id: str, state: EquityState) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO equity (account_id, day, day_start_equity, peak_equity, updated_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (account_id) DO UPDATE SET"
                " day = excluded.day, day_start_equity = excluded.day_start_equity,"
                " peak_equity = excluded.peak_equity, updated_at = excluded.updated_at",
                (
                    account_id,
                    state.day.isoformat(),
                    str(state.day_start_equity),
                    str(state.peak_equity),
                    self._now(),
                ),
            )
