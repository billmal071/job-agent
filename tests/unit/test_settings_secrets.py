"""Settings page never reveals any part of a secret."""

from __future__ import annotations

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base
from job_agent.db.session import get_engine, reset_engine

SECRETS = {
    "gemini_api_key": "gem-SECRET-QzX1",
    "groq_api_key": "gsk-SECRET-QzX2",
    "openrouter_api_key": "or-SECRET-QzX3",
    "openai_api_key": "sk-SECRET-QzX4",
    "anthropic_api_key": "ant-SECRET-QzX5",
    "smtp_user": "me.private@example.com",
    "smtp_password": "pw-SECRET-QzX6",
    "notification_email": "alerts.private@example.com",
}


@pytest.fixture
def client():
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url="sqlite:///:memory:",
        flask_secret_key="t",
        **SECRETS,
    )
    Base.metadata.create_all(get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    reset_engine()


def test_no_secret_fragments_rendered(client):
    html = client.get("/settings/").data.decode()
    for value in SECRETS.values():
        assert value not in html
        assert value.split("@")[0][-4:] not in html
    assert "configured" in html


def test_secret_status_reports_presence_only():
    from job_agent.dashboard.routes.settings_page import _secret_status

    assert _secret_status("") == ""
    assert _secret_status("abcdef123456") == "configured"
