"""Telegram Bot API notification sender."""

from __future__ import annotations

import html
import json
import urllib.request

from job_agent.config import Settings
from job_agent.notifications.base import Notifier, scrub_secrets
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class TelegramNotifier(Notifier):
    """Send notifications via Telegram Bot API."""

    name = "telegram"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.triggers = settings.notifications.telegram.triggers
        self.token = settings.telegram_bot_token
        self.chat_id = settings.telegram_chat_id
        self.api_base = settings.telegram_api_url

    def is_configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def deliver(self, title: str, message: str) -> bool:
        if not self.is_configured():
            log.warning("telegram_not_configured")
            return False

        text = f"<b>{html.escape(title)}</b>\n{html.escape(message)}"
        return self._send_message(text)

    def _send_message(self, text: str) -> bool:
        """Send a message via Telegram Bot API."""
        url = f"{self.api_base}/bot{self.token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode()

        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    log.info("telegram_sent")
                    return True
                log.error("telegram_failed", status=resp.status)
                return False
        except Exception as e:
            log.error("telegram_failed", error=scrub_secrets(str(e), [self.token]))
            return False
