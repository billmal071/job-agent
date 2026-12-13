"""Regression tests for dogfooding findings (confirmations, API jobs, errors)."""

from __future__ import annotations

import json

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base, Job, JobStatus, MatchResult, Platform
from job_agent.db.session import get_engine, get_session, reset_engine


@pytest.fixture
def env():
    reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    reset_engine()


def add_job(settings, platform=Platform.LINKEDIN, status=JobStatus.MATCHED, ext="x1"):
    session = get_session(settings)
    job = Job(
        external_id=ext,
        platform=platform,
        title=f"Role {ext}",
        company=f"Co {ext}",
        url=f"https://example.com/{ext}",
        status=status,
    )
    session.add(job)
    session.flush()
    session.add(MatchResult(job_id=job.id, score=0.8, reasoning="good fit"))
    session.commit()
    jid = job.id
    session.close()
    return jid


def status_of(settings, jid):
    session = get_session(settings)
    try:
        return session.get(Job, jid).status
    finally:
        session.close()


def toast(resp):
    return json.loads(resp.headers["HX-Trigger"])["toast"]


# ---- P0-1: confirmations -------------------------------------------------


def test_overview_apply_approved_confirms_with_count(env):
    c, settings = env
    add_job(settings, status=JobStatus.APPROVED, ext="a")
    add_job(settings, status=JobStatus.APPROVED, ext="b")
    html = c.get("/overview").data.decode()
    assert "Start applying to 2 approved jobs now?" in html
    assert "submits real applications" in html


def test_overview_run_pipeline_confirms(env):
    c, _ = env
    html = c.get("/overview").data.decode()
    seg = html[html.index("/actions/run-pipeline") :][:400]
    assert "hx-confirm" in seg


def test_queue_apply_approved_confirms_with_count(env):
    c, settings = env
    add_job(settings, status=JobStatus.APPROVED, ext="a")
    html = c.get("/queue/").data.decode()
    assert "Start applying to 1 approved job now?" in html


def test_every_apply_trigger_template_has_confirm():
    """Any template that posts to apply-approved / run-pipeline must confirm."""
    import pathlib
    import re

    root = pathlib.Path(__file__).parents[2] / "src/job_agent/dashboard/templates"
    for path in root.rglob("*.html"):
        for m in re.finditer(
            r'hx-post="/actions/(apply-approved|run-pipeline)"', path.read_text()
        ):
            tag_start = path.read_text().rfind("<", 0, m.start())
            tag_end = path.read_text().find(">", m.end())
            assert "hx-confirm" in path.read_text()[tag_start:tag_end], path


# ---- P0-2/4: API jobs: open & apply, undo, manual state ------------------


def test_open_and_apply_undo_restores_status(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE)
    resp = c.post(f"/feed/{jid}/apply")
    t = toast(resp)
    assert status_of(settings, jid) == JobStatus.QUEUED
    assert t["undo"]["status"] == "matched" and t["undo"]["from"] == "queued"
    undo = c.post(t["undo"]["url"], data={"status": "matched", "from": "queued"})
    assert undo.status_code == 200
    assert status_of(settings, jid) == JobStatus.MATCHED


def test_reopening_queued_api_job_offers_no_undo(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    assert "undo" not in toast(c.post(f"/feed/{jid}/apply"))


def test_queued_api_job_shows_persistent_manual_state(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    html = c.get("/").data.decode()  # default "To review" filter
    assert "Opened · manual apply" in html
    assert "Mark applied" in html and "Not applying" in html
    assert "Open &amp; apply" not in html
    assert f'hx-post="/feed/{jid}/mark-applied"' in html
    # panel too
    panel = c.get(f"/feed/{jid}/panel").data.decode()
    assert "Mark applied" in panel and "Not applying" in panel


def test_browser_job_queued_has_no_manual_state(env):
    c, settings = env
    add_job(settings, Platform.LINKEDIN, JobStatus.QUEUED)
    html = c.get("/").data.decode()
    assert "manual apply" not in html and "Mark applied" not in html


def test_mark_applied_and_undo(env):
    c, settings = env
    jid = add_job(settings, Platform.LEVER, JobStatus.QUEUED)
    resp = c.post(f"/feed/{jid}/mark-applied")
    assert resp.status_code == 200
    assert status_of(settings, jid) == JobStatus.APPLIED
    t = toast(resp)
    assert t["undo"]["from"] == "applied"
    assert (
        c.post(
            t["undo"]["url"], data={"status": "queued", "from": "applied"}
        ).status_code
        == 200
    )
    assert status_of(settings, jid) == JobStatus.QUEUED


def test_mark_applied_rejected_for_browser_platform(env):
    c, settings = env
    jid = add_job(settings, Platform.LINKEDIN, JobStatus.QUEUED)
    assert c.post(f"/feed/{jid}/mark-applied").status_code == 400
    assert status_of(settings, jid) == JobStatus.QUEUED


def test_cannot_undo_a_real_application(env):
    c, settings = env
    jid = add_job(settings, Platform.LINKEDIN, JobStatus.APPLIED)
    resp = c.post(f"/feed/{jid}/undo", data={"status": "queued", "from": "applied"})
    assert resp.status_code == 400
    assert status_of(settings, jid) == JobStatus.APPLIED


def test_not_applying_skips_manual_job(env):
    c, settings = env
    jid = add_job(settings, Platform.ASHBY, JobStatus.QUEUED)
    assert c.post(f"/feed/{jid}/skip").status_code == 200
    assert status_of(settings, jid) == JobStatus.SKIPPED


def test_card_route_renders_fresh_card(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    html = c.get(f"/feed/{jid}/card?status=review").data.decode()
    assert "Mark applied" in html and f'data-job-id="{jid}"' in html
    assert c.get("/feed/99999/card").status_code == 404


# ---- P0-3: queue approve excludes API jobs --------------------------------


def test_approve_all_skips_api_jobs(env):
    c, settings = env
    b = add_job(settings, Platform.LINKEDIN, JobStatus.QUEUED, "b")
    a = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, "a")
    html = c.post("/queue/approve-all").data.decode()
    assert "Approved 1 job" in html and "manual apply" in html
    assert status_of(settings, b) == JobStatus.APPROVED
    assert status_of(settings, a) == JobStatus.QUEUED


def test_single_approve_rejects_api_job(env):
    c, settings = env
    a = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, "a")
    assert c.post(f"/queue/approve/{a}").status_code == 409
    assert status_of(settings, a) == JobStatus.QUEUED


def test_bulk_approve_skips_api_jobs(env):
    c, settings = env
    b = add_job(settings, Platform.LINKEDIN, JobStatus.QUEUED, "b")
    a = add_job(settings, Platform.REMOTIVE, JobStatus.QUEUED, "a")
    resp = c.post("/queue/bulk-action", json={"action": "approve", "job_ids": [a, b]})
    assert resp.get_json()["skipped_api"] == 1
    assert status_of(settings, a) == JobStatus.QUEUED
    assert status_of(settings, b) == JobStatus.APPROVED


def test_apply_approved_count_excludes_stranded_api_jobs(env):
    c, settings = env
    add_job(settings, Platform.LINKEDIN, JobStatus.APPROVED, "b")
    add_job(settings, Platform.GREENHOUSE, JobStatus.APPROVED, "a")
    assert "Apply approved (1)" in c.get("/").data.decode()
    assert "Apply approved (1)" in c.get("/feed/approved-action").data.decode()
    # stranded API job still gets the manual path
    assert "Mark applied" in c.get("/queue/").data.decode()


def test_queue_awaiting_count_excludes_api_jobs(env):
    c, settings = env
    add_job(settings, Platform.LINKEDIN, JobStatus.QUEUED, "b")
    add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, "a")
    html = c.get("/queue/").data.decode()
    assert "Approve all (1)" in html
    assert "1 to apply by hand" in html
