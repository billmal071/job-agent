"""Dogfood round 12: opened_at migration and idempotence."""

from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db import session as dbs
from job_agent.db.models import Base, Job, JobStatus, Platform


def test_opened_at_added_to_old_schema_idempotently(tmp_path):
    path = tmp_path / "old.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE jobs DROP COLUMN opened_at"))
    eng.dispose()

    settings = SimpleNamespace(db_path=f"sqlite:///{path}")
    dbs.reset_engine()
    try:
        assert dbs.schema_needs_migration(settings)
        dbs.init_db(settings)
        dbs.init_db(settings)  # second run must be a no-op
        assert not dbs.schema_needs_migration(settings)
        insp = inspect(dbs.get_engine(settings))
        assert "opened_at" in {c["name"] for c in insp.get_columns("jobs")}
    finally:
        dbs.reset_engine()


# ---- cosmetic fixes ---------------------------------------------------------


@pytest.fixture
def env():
    dbs.reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(dbs.get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    dbs.reset_engine()


def _job(settings, status, reason="", platform=Platform.LINKEDIN):
    s = dbs.get_session(settings)
    job = Job(
        external_id="e1",
        platform=platform,
        title="Role",
        company="Co",
        status=status,
        skip_reason=reason,
    )
    s.add(job)
    s.commit()
    jid = job.id
    s.close()
    return jid


def test_skipped_card_shows_reason_and_hides_dead_actions(env):
    c, settings = env
    jid = _job(settings, JobStatus.SKIPPED, "Skipped: US-only role (not eligible)")
    html = c.get("/?status=skipped").data.decode()
    assert "Skipped: US-only role" in html
    assert "act-apply" not in html and "act-skip" not in html
    panel = c.get(f"/feed/{jid}/panel").data.decode()
    assert "Why it was skipped" in panel and "data-job-action" not in panel


def test_actionable_card_keeps_buttons(env):
    c, settings = env
    _job(settings, JobStatus.MATCHED)
    html = c.get("/").data.decode()
    assert "act-apply" in html and "act-skip" in html


def test_empty_queue_hides_shortcut_hints_by_css():
    css = (
        pathlib.Path(__file__).parents[2]
        / "src/job_agent/dashboard/static/css/feed.css"
    ).read_text()
    assert ".feed-results:has(.empty-state) ~ .shortcuts" in css


def test_run_reason_wraps_instead_of_overrunning():
    css = (
        pathlib.Path(__file__).parents[2]
        / "src/job_agent/dashboard/static/css/feed.css"
    ).read_text()
    line = next(ln for ln in css.splitlines() if ln.startswith(".run-reason"))
    assert "white-space: normal" in line


def test_unopened_api_job_has_no_manual_tag(env):
    c, settings = env
    _job(settings, JobStatus.QUEUED, platform=Platform.GREENHOUSE)
    html = c.get("/queue/").data.decode()
    assert "Open &amp; apply" in html and "Manual apply" not in html
