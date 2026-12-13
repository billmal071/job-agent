"""Email notification sender via SMTP."""

from __future__ import annotations

import smtplib
from email.mime.text import MIMEText

from job_agent.config import Settings
from job_agent.notifications.base import Notifier, scrub_secrets
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class EmailNotifier(Notifier):
    """Send notifications via email."""

    name = "email"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.triggers = settings.notifications.email.triggers

    def is_configured(self) -> bool:
        s = self.settings
        return bool(s.smtp_user and s.smtp_password and s.notification_email)

    def deliver(self, title: str, message: str) -> bool:
        if not self.settings.smtp_user or not self.settings.notification_email:
            log.warning("email_not_configured")
            return False

        try:
            msg = MIMEText(message)
            msg["Subject"] = f"[Job Agent] {title}"
            msg["From"] = self.settings.smtp_user
            msg["To"] = self.settings.notification_email

            with smtplib.SMTP(
                self.settings.smtp_host, self.settings.smtp_port, timeout=10
            ) as server:
                server.starttls()
                server.login(self.settings.smtp_user, self.settings.smtp_password)
                server.send_message(msg)

            log.info("email_sent", to=self.settings.notification_email, title=title)
            return True
        except Exception as e:
            log.error(
                "email_failed",
                error=scrub_secrets(str(e), [self.settings.smtp_password]),
            )
            return False
