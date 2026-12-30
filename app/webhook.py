"""The public endpoints: POST /webhook and GET /health."""

import hmac
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from app.config import Settings
from app.models import Alert
from app.notifier import Notifier
from app.storage import DuplicateAlertError, Storage
from app.worker import TradeWorker

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 16 * 1024


@dataclass(frozen=True)
class Services:
    """Everything the endpoints need. Stored on app.state.services."""

    settings: Settings
    storage: Storage
    worker: TradeWorker
    notifier: Notifier
    clock: Callable[[], datetime]


def secrets_match(given: object, expected: str) -> bool:
    """Compare in constant time. Anything that is not a string does not match."""
    if not isinstance(given, str):
        return False
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"), expected.encode())


@router.post("/webhook", status_code=202)
async def receive_alert(request: Request) -> dict[str, str]:
    """Validate and save an alert, then reply. The worker trades it afterwards.

    TradingView sends a webhook again after most 5xx replies but not after a 4xx, so a
    rejected alert gets a 4xx and only a temporary problem gets a 503.
    """
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "request body is too large")
    services: Services = request.app.state.services
    return await run_in_threadpool(_accept, services, bytes(body))


def _accept(services: Services, body: bytes) -> dict[str, str]:
    payload = _parse(body)
    # Check the secret first, so that strangers learn nothing about the alert format.
    expected = services.settings.webhook_secret.get_secret_value()
    if not secrets_match(payload.get("secret"), expected):
        logger.warning("Rejected a webhook with a wrong or missing secret")
        raise HTTPException(401, "wrong or missing secret")

    alert_id = str(payload.get("alert_id"))[:128]
    try:
        alert = Alert.model_validate(payload)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False, include_context=False)
        )
        _reject(services, 422, alert_id, f"invalid alert: {problems}")

    age = services.clock() - alert.timestamp
    if age > timedelta(seconds=services.settings.alert_max_age_seconds):
        _reject(services, 422, alert_id, f"alert is too old: {age.total_seconds():.0f} seconds")
    if -age > timedelta(seconds=services.settings.alert_max_future_seconds):
        _reject(services, 422, alert_id, "alert timestamp is in the future")

    if not services.worker.alive:
        raise HTTPException(503, "worker is not running")
    try:
        services.storage.add_alert(alert)
    except DuplicateAlertError:
        _reject(services, 409, alert_id, "duplicate alert_id")
    except sqlite3.Error as exc:
        logger.exception("Could not save an alert")
        raise HTTPException(503, "could not save the alert") from exc
    services.worker.wake()
    return {"status": "accepted", "alert_id": alert.alert_id}


def _parse(body: bytes) -> dict[str, Any]:
    def refuse_constant(name: str) -> NoReturn:
        raise ValueError(f"{name} is not valid JSON")

    try:
        payload = json.loads(body, parse_float=Decimal, parse_constant=refuse_constant)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "body must be a JSON object")
    return payload


def _reject(services: Services, status: int, alert_id: str, reason: str) -> NoReturn:
    """Record an authenticated alert that was refused before it reached the queue."""
    message = f"Alert {alert_id} rejected: {reason}"
    logger.warning(message)
    try:
        services.storage.add_event("warning", "webhook", message)
    except sqlite3.Error:
        logger.exception("Could not save an event")
    services.notifier.notify(message)
    raise HTTPException(status, reason)


@router.get("/health")
def health(request: Request) -> dict[str, str | bool | None]:
    services: Services = request.app.state.services
    kill_switch: bool | None
    try:
        kill_switch = services.storage.kill_switch_on()
    except sqlite3.Error:
        logger.exception("Could not read the kill switch")
        kill_switch = None
    healthy = services.worker.broker_connected and kill_switch is not None
    return {
        "status": "ok" if healthy else "degraded",
        "mode": services.settings.broker,
        "broker_connected": services.worker.broker_connected,
        "kill_switch": kill_switch,
    }
