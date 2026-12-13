"""Notification dispatchers for email, webhooks, Discord, and Telegram."""

from __future__ import annotations

from job_agent.config import Settings
from job_agent.notifications.base import Notifier
from job_agent.notifications.discord_notifier import DiscordNotifier
from job_agent.notifications.email_notifier import EmailNotifier
from job_agent.notifications.telegram_notifier import TelegramNotifier
from job_agent.notifications.webhook_notifier import WebhookNotifier
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

__all__ = [
    "DiscordNotifier",
    "EmailNotifier",
    "Notifier",
    "TelegramNotifier",
    "WebhookNotifier",
    "channel_status",
    "format_job_notification",
    "notify_all",
    "send_test_notifications",
]

_CHANNELS: list[tuple[str, type[Notifier]]] = [
    ("email", EmailNotifier),
    ("webhook", WebhookNotifier),
    ("telegram", TelegramNotifier),
    ("discord", DiscordNotifier),
]

# Last delivery result per channel, in-process only (shown read-only in Settings).
_last_result: dict[str, dict] = {}


def _record(channel: str, ok: bool) -> None:
    from datetime import datetime, timezone

    _last_result[channel] = {"ok": ok, "at": datetime.now(timezone.utc)}


def _enabled(settings: Settings, channel: str) -> bool:
    return bool(getattr(settings.notifications, channel).enabled)


def notify_all(
    settings: Settings, title: str, message: str, event_type: str
) -> dict[str, bool]:
    """Send to all enabled channels whose triggers include event_type.

    Returns channel -> success. Never raises: a failing channel is isolated.
    """
    results: dict[str, bool] = {}
    for channel, cls in _CHANNELS:
        if not _enabled(settings, channel):
            continue
        try:
            notifier = cls(settings)
            if not notifier.should_notify(event_type, notifier.triggers):  # type: ignore[attr-defined]
                continue
            ok = notifier.send(title, message, event_type)
        except Exception as e:  # pragma: no cover - defensive
            log.error("notify_channel_error", channel=channel, error=type(e).__name__)
            ok = False
        results[channel] = ok
        _record(channel, ok)
    return results


def send_test_notifications(settings: Settings) -> dict[str, bool | None]:
    """Send one clearly labelled test message to each enabled channel.

    Value is True/False for success, or None if enabled but not configured.
    Triggers are bypassed on purpose.
    """
    results: dict[str, bool | None] = {}
    title = "TEST ALERT (job-agent notify-test)"
    message = "This is a test message from job-agent. No action needed."
    for channel, cls in _CHANNELS:
        if not _enabled(settings, channel):
            continue
        try:
            notifier = cls(settings)
            if not notifier.is_configured():
                results[channel] = None
                continue
            ok = notifier.deliver(title, message)
        except Exception as e:  # pragma: no cover - defensive
            log.error("notify_channel_error", channel=channel, error=type(e).__name__)
            ok = False
        results[channel] = ok
        _record(channel, ok)
    return results


def channel_status(settings: Settings) -> list[dict]:
    """Read-only per-channel status (no secrets) for the Settings page."""
    rows = []
    for channel, cls in _CHANNELS:
        cfg = getattr(settings.notifications, channel)
        last = _last_result.get(channel)
        rows.append(
            {
                "name": channel,
                "enabled": bool(cfg.enabled),
                "configured": cls(settings).is_configured(),
                "triggers": list(cfg.triggers),
                "last_ok": last["ok"] if last else None,
                "last_at": last["at"] if last else None,
            }
        )
    return rows


def format_job_notification(
    event: str, title: str, company: str, score: float | None = None, url: str = ""
) -> str:
    """Format a job event into a notification message."""
    parts = [f"{title} @ {company}"]
    if score is not None:
        parts.append(f"Score: {score:.2f}")
    if url:
        parts.append(url)
    return "\n".join(parts)
