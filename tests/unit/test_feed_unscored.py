"""Discovered-but-unscored jobs stay out of the default feed; skip reasons show."""

from __future__ import annotations

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base, Job, JobStatus, MatchResult, Platform
from job_agent.db.session import get_engine, get_session, reset_engine


@pytest.fixture
def client():
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    s = get_session(settings)
    scored = Job(
        external_id="m1",
        platform=Platform.GREENHOUSE,
        title="Scored Role",
        company="ScoredCo",
        status=JobStatus.MATCHED,
        remote=True,
        region="Asia",
    )
    s.add(scored)
    s.flush()
    s.add(MatchResult(job_id=scored.id, score=0.8, reasoning="good fit"))
    for i in range(3):
        s.add(
            Job(
                external_id=f"d{i}",
                platform=Platform.LEVER,
                title=f"Unscored Role {i}",
                company=f"UnscoredCo{i}",
                status=JobStatus.DISCOVERED,
            )
        )
    s.add(
        Job(
            external_id="s1",
            platform=Platform.ASHBY,
            title="Staff Engineer",
            company="SkipCo",
            status=JobStatus.SKIPPED,
            skip_reason="Skipped: Staff+ role",
        )
    )
    s.commit()
    s.close()
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    reset_engine()


def test_default_view_hides_unscored(client):
    html = client.get("/").data.decode()
    assert "Scored Role" in html
    assert "Unscored Role" not in html
    assert "3 jobs not scored yet" in html


def test_not_scored_filter_lists_them_with_count(client):
    html = client.get("/?status=unscored").data.decode()
    assert all(f"Unscored Role {i}" in html for i in range(3))
    assert "Scored Role" not in html.replace("Unscored Role", "")
    assert "Not scored (3)" in html


def test_all_view_still_includes_everything(client):
    html = client.get("/?status=all").data.decode()
    assert "Scored Role" in html and "Unscored Role 0" in html


def test_skipped_view_shows_reason_and_region_tag(client):
    html = client.get("/?status=skipped").data.decode()
    assert "Skipped: Staff+ role" in html
    html = client.get("/").data.decode()
    assert "Asia only" in html


def test_runs_page_shows_completed_with_errors_and_failed(client):
    from job_agent.db.models import AgentRun, RunStatus

    settings = client.application.config["SETTINGS"]
    s = get_session(settings)
    s.add(
        AgentRun(
            status=RunStatus.COMPLETED,
            error_message="Completed with 2 errors",
            platform="all",
        )
    )
    s.add(
        AgentRun(
            status=RunStatus.FAILED,
            error_message="AI provider unavailable: 3/3 calls failed",
            platform="all",
        )
    )
    s.add(AgentRun(status=RunStatus.COMPLETED, platform="all"))
    s.commit()
    s.close()
    html = client.get("/runs/").data.decode()
    assert "Completed with 2 errors" in html
    assert "AI provider unavailable: 3/3 calls failed" in html
    assert html.count("badge-green") >= 1


def test_run_failure_alert_is_sent_once_per_collector():
    from unittest.mock import patch

    from job_agent.notifications.service import AlertCollector

    settings = Settings(_env_file=None, database_url="sqlite:///:memory:")
    c = AlertCollector(settings)
    c.add_run_failure("AI provider unavailable", "3/3 calls failed")
    c.add_run_failure("AI provider unavailable", "again")
    with patch("job_agent.notifications.notify_all") as sent:
        c.flush()
        c.flush()
    assert sent.call_count == 1
    assert sent.call_args.args[3] == "failed"
    assert "3/3 calls failed" in sent.call_args.args[2]
