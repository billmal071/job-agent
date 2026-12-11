"""Tests for the review-first jobs feed."""

from __future__ import annotations

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import (
    Base,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
from job_agent.db.session import get_engine, get_session, reset_engine


@pytest.fixture
def client():
    reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    session = get_session(settings)
    for i, (plat, score) in enumerate(
        [(Platform.LINKEDIN, 0.9), (Platform.INDEED, 0.4), (Platform.DICE, 0.7)]
    ):
        job = Job(
            external_id=f"f{i}",
            platform=plat,
            title=f"Role {i}",
            company=f"Co{i}",
            status=JobStatus.MATCHED,
        )
        session.add(job)
        session.flush()
        session.add(MatchResult(job_id=job.id, score=score, reasoning=f"why{i}"))
    session.commit()

    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    reset_engine()


def _hx(client, url):
    return client.get(
        url, headers={"HX-Request": "true", "HX-Target": "feed-results"}
    ).data.decode()


def test_feed_ranked_by_score(client):
    c, _ = client
    html = c.get("/").data.decode()
    assert html.index("Role 0") < html.index("Role 2") < html.index("Role 1")


def test_feed_filters(client):
    c, _ = client
    html = _hx(c, "/?min_score=60")
    assert "Role 0" in html and "Role 2" in html and "Role 1" not in html
    html = _hx(c, "/?platform=indeed")
    assert "Role 1" in html and "Role 0" not in html
    html = _hx(c, "/?q=co2")
    assert "Role 2" in html and "Role 0" not in html


def test_feed_skip_and_apply(client):
    c, settings = client
    resp = c.post("/feed/1/skip")
    assert resp.status_code == 200
    assert "toast" in resp.headers["HX-Trigger"]
    assert c.post("/feed/2/apply").status_code == 200
    session = get_session(settings)
    assert session.get(Job, 1).status == JobStatus.SKIPPED
    assert session.get(Job, 2).status == JobStatus.APPROVED
    session.close()
    assert c.post("/feed/999/skip").status_code == 404
    assert "Role 0" not in _hx(c, "/")


def test_feed_panel_and_save(client):
    c, _ = client
    assert b"Role 0" in c.get("/feed/1/panel").data
    assert c.get("/feed/999/panel").status_code == 404
    assert b"bi-bookmark-fill" in c.post("/feed/1/save").data


def test_overview_moved(client):
    c, _ = client
    assert c.get("/overview").status_code == 200
