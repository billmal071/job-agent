"""Round 10 regressions: settings validation, hung-endpoint flush, Groq model."""

from __future__ import annotations

import threading
import time

import pytest

from job_agent.ai.client import DEFAULT_MODELS
from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base
from job_agent.db.session import get_engine, reset_engine
from job_agent.notifications import service
from job_agent.notifications.service import AlertCollector, JobAlert


@pytest.fixture
def client(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import settings_page

    monkeypatch.setattr(settings_page, "_ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(settings_page, "_ENV_EXAMPLE_PATH", tmp_path / "none")
    reset_engine()
    settings = Settings(
        _env_file=None, database_url="sqlite:///:memory:", flask_secret_key="t"
    )
    Base.metadata.create_all(get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.settings = settings
        c.env = tmp_path / ".env"
        yield c
    reset_engine()


@pytest.mark.parametrize(
    "auto,review",
    [
        ("5", "0.7"),
        ("nan", "0.7"),
        ("0.9", "-1"),
        ("0.6", "0.8"),
        ("high", "0.7"),
        ("0.9", "0,7"),
    ],
)
def test_invalid_thresholds_rejected(client, auto, review):
    before = (
        client.settings.matching.auto_apply_threshold,
        client.settings.matching.review_threshold,
    )
    resp = client.post(
        "/settings/thresholds",
        data={"auto_apply_threshold": auto, "review_threshold": review},
        follow_redirects=True,
    )
    assert b"Thresholds updated" not in resp.data
    after = (
        client.settings.matching.auto_apply_threshold,
        client.settings.matching.review_threshold,
    )
    assert after == before
    assert not client.env.exists()


def test_valid_thresholds_saved(client):
    client.post(
        "/settings/thresholds",
        data={"auto_apply_threshold": "0.85", "review_threshold": "0.65"},
    )
    assert client.settings.matching.auto_apply_threshold == 0.85
    assert client.settings.matching.review_threshold == 0.65
    assert client.env.read_text().splitlines() == [
        "JOB_AGENT_MATCHING__AUTO_APPLY_THRESHOLD=0.85",
        "JOB_AGENT_MATCHING__REVIEW_THRESHOLD=0.65",
    ]


def test_blank_threshold_keeps_its_value_but_is_still_compared(client):
    client.settings.matching.auto_apply_threshold = 0.8
    client.settings.matching.review_threshold = 0.7
    client.post("/settings/thresholds", data={"auto_apply_threshold": "0.6"})
    assert client.settings.matching.auto_apply_threshold == 0.8
    client.post("/settings/thresholds", data={"auto_apply_threshold": "0.75"})
    assert client.settings.matching.auto_apply_threshold == 0.75
    assert client.settings.matching.review_threshold == 0.7


def test_openai_provider_saved(client):
    client.post(
        "/settings/ai-provider",
        data={"ai_provider": "openai", "openai_api_key": "sk-test"},
    )
    assert client.settings.ai_provider == "openai"
    assert client.settings.openai_api_key == "sk-test"
    assert "JOB_AGENT_AI_PROVIDER=openai" in client.env.read_text()


@pytest.mark.parametrize("sep", ["\n", "\r", "\x0b", "\x85", "\u2028"])
@pytest.mark.parametrize(
    "path,field,extra",
    [
        ("/settings/ai-provider", "groq_api_key", {"ai_provider": "groq"}),
        ("/settings/email", "smtp_password", {"smtp_user": "me@example.com"}),
    ],
)
def test_multiline_secret_rejected(client, path, field, extra, sep):
    before = (client.settings.ai_provider, client.settings.smtp_user)
    client.post(path, data={**extra, field: f"abc{sep}JOB_AGENT_X=1"})
    assert not client.env.exists()
    assert getattr(client.settings, field) == ""
    assert (client.settings.ai_provider, client.settings.smtp_user) == before


def test_groq_default_model_is_not_the_retired_one():
    assert "llama-3.3" not in DEFAULT_MODELS["groq"]


def test_flush_does_not_keep_process_alive_for_hung_endpoint(monkeypatch):
    release = threading.Event()

    def hang(*a, **k):
        release.wait(30)
        return {}

    monkeypatch.setattr(service, "FLUSH_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr("job_agent.notifications.notify_all", hang)
    c = AlertCollector(Settings(_env_file=None))
    c.add(JobAlert("queued", 1, "t", "c", "greenhouse", "u", 0.8))
    try:
        start = time.monotonic()
        c.flush()
        assert time.monotonic() - start < 5
        worker = [t for t in threading.enumerate() if t.name == "notify"]
        assert worker and all(t.daemon for t in worker)
    finally:
        release.set()
