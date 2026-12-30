"""Optional notifications. Sending one must never raise an error or delay a trade."""

import logging
from queue import Full, Queue
from threading import Thread
from typing import Protocol

import httpx2

from app.config import Settings

logger = logging.getLogger(__name__)

API_URL = "https://api.telegram.org"
MAX_TEXT_LENGTH = 4000
QUEUE_SIZE = 100


class Notifier(Protocol):
    def notify(self, text: str) -> None:
        """Queue a message and return at once."""

    def close(self) -> None: ...


class NullNotifier:
    """Used when no notification service is configured."""

    def notify(self, text: str) -> None:
        pass

    def close(self) -> None:
        pass


class TelegramNotifier:
    """Sends messages from its own thread. Messages are dropped when Telegram cannot keep up."""

    def __init__(
        self, token: str, chat_id: str, transport: httpx2.BaseTransport | None = None
    ) -> None:
        self._url = f"{API_URL}/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._client = httpx2.Client(timeout=10, transport=transport)
        self._queue: Queue[str | None] = Queue(maxsize=QUEUE_SIZE)
        self._thread = Thread(target=self._run, name="telegram", daemon=True)
        self._thread.start()

    def notify(self, text: str) -> None:
        try:
            self._queue.put_nowait(text[:MAX_TEXT_LENGTH])
        except Full:
            logger.warning("Telegram queue is full; a message was dropped")

    def close(self, timeout: float = 5) -> None:
        """Give queued messages a short time to go out."""
        try:
            self._queue.put_nowait(None)
        except Full:
            return
        self._thread.join(timeout)

    def _run(self) -> None:
        while (text := self._queue.get()) is not None:
            try:
                response = self._client.post(
                    self._url, json={"chat_id": self._chat_id, "text": text}
                )
                if not response.is_success:
                    logger.warning("Telegram answered with status %s", response.status_code)
            except Exception as exc:
                # The error text can contain the URL, and the URL contains the token.
                logger.warning("Telegram message failed: %s", type(exc).__name__)
        self._client.close()


def build_notifier(settings: Settings) -> Notifier:
    if settings.telegram_bot_token is None or settings.telegram_chat_id is None:
        return NullNotifier()
    return TelegramNotifier(
        settings.telegram_bot_token.get_secret_value(), settings.telegram_chat_id
    )
