"""Generic webhook notification sender (Slack, plus legacy Discord)."""

from __future__ import annotations

import json
from urllib.request import Request, urlopen

from job_agent.config import Settings
from job_agent.notifications.base import Notifier, scrub_secrets
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


def post_json(url: str, payload: dict) -> None:
    """POST JSON to a webhook URL (10s timeout)."""
    data = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=10):
        pass


def discord_payload(title: str, message: str) -> dict:
    return {
        "embeds": [
            {
                "title": f"Job Agent: {title}"[:256],
                "description": message[:4000],
                "color": 5814783,
            }
        ]
    }


class WebhookNotifier(Notifier):
    """Send notifications via generic webhooks (Slack; legacy Discord).

    When the dedicated Discord channel is enabled, Discord is left to
    DiscordNotifier so the same message is never sent twice.
    """

    name = "webhook"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.triggers = settings.notifications.webhook.triggers

    def _secrets(self) -> list[str]:
        return [self.settings.slack_webhook_url, self.settings.discord_webhook_url]

    def _legacy_discord(self) -> bool:
        return bool(
            self.settings.discord_webhook_url
            and not self.settings.notifications.discord.enabled
        )

    def is_configured(self) -> bool:
        return bool(self.settings.slack_webhook_url) or self._legacy_discord()

    def deliver(self, title: str, message: str) -> bool:
        if not self.is_configured():
            return False
        success = True
        if self.settings.slack_webhook_url:
            success = self._send_slack(title, message) and success
        if self._legacy_discord():
            success = self._send_discord(title, message) and success
        return success

    def _send_slack(self, title: str, message: str) -> bool:
        try:
            payload = {
                "blocks": [
                    {
                        "type": "header",
                        "text": {"type": "plain_text", "text": f"Job Agent: {title}"},
                    },
                    {"type": "section", "text": {"type": "mrkdwn", "text": message}},
                ]
            }
            post_json(self.settings.slack_webhook_url, payload)
            log.info("slack_notification_sent", title=title)
            return True
        except Exception as e:
            log.error(
                "slack_notification_failed",
                error=scrub_secrets(str(e), self._secrets()),
            )
            return False

    def _send_discord(self, title: str, message: str) -> bool:
        try:
            post_json(
                self.settings.discord_webhook_url, discord_payload(title, message)
            )
            log.info("discord_notification_sent", title=title)
            return True
        except Exception as e:
            log.error(
                "discord_notification_failed",
                error=scrub_secrets(str(e), self._secrets()),
            )
            return False
