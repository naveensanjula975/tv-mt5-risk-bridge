"""Optional notifications. Sending one must never raise an error or delay a trade."""

from typing import Protocol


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
