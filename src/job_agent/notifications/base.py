"""Abstract notifier base class and secret scrubbing."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

_URL_SECRET_PATTERNS = [
    re.compile(r"(api\.telegram\.org/bot)[^/\s'\"]+"),
    re.compile(r"(/api/webhooks/\d+/)[^/\s'\"?]+"),
    re.compile(r"(hooks\.slack\.com/services/)[^\s'\"]+"),
]


def scrub_secrets(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Remove known secret values and token-bearing URL parts from text."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    for pat in _URL_SECRET_PATTERNS:
        out = pat.sub(r"\1***", out)
    return out


class Notifier(ABC):
    """Abstract base for notification channels."""

    #: channel name used in results/status
    name = ""

    def send(self, title: str, message: str, event_type: str = "") -> bool:
        """Send if the event matches this channel's triggers. True on success."""
        triggers = getattr(self, "triggers", [])
        if not self.should_notify(event_type, triggers):
            return False
        return self.deliver(title, message)

    @abstractmethod
    def deliver(self, title: str, message: str) -> bool:
        """Deliver unconditionally (no trigger check). True on success."""

    @abstractmethod
    def is_configured(self) -> bool:
        """Whether credentials needed for this channel are present."""

    def should_notify(self, event_type: str, triggers: list[str]) -> bool:
        """Check if this event type should trigger a notification."""
        return event_type in triggers
