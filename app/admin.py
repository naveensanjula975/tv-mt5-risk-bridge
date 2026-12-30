"""The authenticated kill switch endpoint."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.webhook import Services, secrets_match

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    services: Services = request.app.state.services
    given = credentials.credentials if credentials else None
    if not secrets_match(given, services.settings.admin_token.get_secret_value()):
        logger.warning("Rejected an admin request with a wrong or missing token")
        raise HTTPException(
            401, "wrong or missing admin token", headers={"WWW-Authenticate": "Bearer"}
        )


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


class KillSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    reason: str = Field(default="", max_length=200)


@router.post("/kill-switch")
def set_kill_switch(change: KillSwitchRequest, request: Request) -> dict[str, bool]:
    """Turn the kill switch on or off. It blocks new trades but never close alerts."""
    services: Services = request.app.state.services
    services.storage.set_kill_switch(change.enabled)
    message = f"Kill switch turned {'ON' if change.enabled else 'OFF'}"
    if change.reason:
        message += f": {change.reason}"
    logger.warning(message)
    services.storage.add_event("warning", "admin", message)
    services.notifier.notify(message)
    return {"kill_switch": change.enabled}
