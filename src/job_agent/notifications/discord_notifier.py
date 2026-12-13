"""Discord webhook notification sender."""

from __future__ import annotations

from job_agent.config import Settings
from job_agent.notifications.base import Notifier, scrub_secrets
from job_agent.notifications.webhook_notifier import discord_payload, post_json
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class DiscordNotifier(Notifier):
    """Send notifications to a Discord channel via webhook URL."""

    name = "discord"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.triggers = settings.notifications.discord.triggers
        self.url = settings.discord_webhook_url

    def is_configured(self) -> bool:
        return bool(self.url)

    def deliver(self, title: str, message: str) -> bool:
        if not self.url:
            log.warning("discord_not_configured")
            return False
        try:
            post_json(self.url, discord_payload(title, message))
            log.info("discord_sent", title=title)
            return True
        except Exception as e:
            log.error("discord_failed", error=scrub_secrets(str(e), [self.url]))
            return False
