"""Regression tests for dogfooding findings (confirmations, API jobs, errors)."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Base,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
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


def add_job(
    settings,
    platform=Platform.LINKEDIN,
    status=JobStatus.MATCHED,
    ext="x1",
    opened=False,
):
    session = get_session(settings)
    job = Job(
        external_id=ext,
        platform=platform,
        title=f"Role {ext}",
        company=f"Co {ext}",
        url=f"https://example.com/{ext}",
        status=status,
        opened_at=datetime(2026, 1, 1) if opened else None,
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
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, opened=True)
    assert "undo" not in toast(c.post(f"/feed/{jid}/apply"))


def test_pipeline_queued_api_job_offers_open_and_apply(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    html = c.get("/").data.decode()
    assert "Open &amp; apply" in html and "Mark applied" not in html
    assert 'data-open-url="https://example.com/x1"' in html
    panel = c.get(f"/feed/{jid}/panel").data.decode()
    assert "Open &amp; apply" in panel and "Mark applied" not in panel


def test_open_and_apply_stamps_opened_at_then_shows_manual_state(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    assert c.post(f"/feed/{jid}/apply").status_code == 200
    session = get_session(settings)
    assert session.get(Job, jid).opened_at is not None
    session.close()
    assert "Mark applied" in c.get("/").data.decode()


def test_undo_open_and_apply_clears_opened_at(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE)
    t = toast(c.post(f"/feed/{jid}/apply"))
    c.post(t["undo"]["url"], data={"status": "matched", "from": "queued"})
    session = get_session(settings)
    job = session.get(Job, jid)
    assert job.status == JobStatus.MATCHED and job.opened_at is None
    session.close()


def test_queued_api_job_shows_persistent_manual_state(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, opened=True)
    html = c.get("/").data.decode()  # default "To review" filter
    assert "Manual apply" in html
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
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, opened=True)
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


# ---- P1-7: profiles + run errors -------------------------------------------


def test_profiles_dir_is_project_root_not_cwd(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import actions

    assert actions.PROFILES_DIR.is_absolute()
    monkeypatch.chdir(tmp_path)
    assert actions.profiles_dir() == actions.PROFILES_DIR
    assert "example.yaml" not in actions._get_profiles()


def test_no_profile_discovery_returns_clear_message(env, tmp_path, monkeypatch):
    from job_agent.dashboard.routes import actions

    c, _ = env
    empty = tmp_path / "profiles"
    empty.mkdir()
    monkeypatch.setattr(actions, "PROFILES_DIR", empty)
    monkeypatch.chdir(tmp_path)
    resp = c.post("/actions/discover-only")
    body = resp.data.decode()
    assert resp.status_code == 400
    assert 'id="action-status"' in body  # swappable, keeps later runs working
    assert "No profile found" in body and str(empty) not in body  # relative path only
    page = c.get("/").data.decode()
    assert (
        "No profile found in <code>profiles</code>" in page and str(empty) not in page
    )
    assert 'id="run-discovery"' in page
    seg = page[page.index('id="run-discovery"') :][:400]
    assert "disabled" in seg


def test_lost_task_status_is_404_and_stops_polling(env):
    c, _ = env
    resp = c.get("/actions/status/nope")
    body = resp.data.decode()
    assert resp.status_code == 404
    assert 'id="action-status"' in body and "hx-trigger" not in body
    assert "lost" in body


# ---- P1-8/9: jobs table pagination, bad params, 404s -----------------------


def test_jobs_table_paginates_with_real_total(env):
    from job_agent.dashboard.routes.jobs import PER_PAGE

    c, settings = env
    session = get_session(settings)
    for i in range(PER_PAGE + 5):
        session.add(
            Job(
                external_id=f"p{i}",
                platform=Platform.LINKEDIN,
                title=f"T{i}",
                company="C",
                status=JobStatus.DISCOVERED,
            )
        )
    session.commit()
    session.close()
    html = c.get("/jobs/").data.decode()
    assert f"1&ndash;{PER_PAGE} of {PER_PAGE + 5}" in html
    assert "Page 1 of 2" in html and "page=2" in html
    page2 = c.get("/jobs/?page=2&status=discovered").data.decode()
    assert f"{PER_PAGE + 1}&ndash;{PER_PAGE + 5} of {PER_PAGE + 5}" in page2
    assert "status=discovered" in page2 and "page=1" in page2
    # out-of-range / garbage pages clamp instead of erroring
    assert c.get("/jobs/?page=999").status_code == 200
    assert c.get("/jobs/?page=abc").status_code == 200
    assert c.get("/jobs/?page=-3").status_code == 200


def test_jobs_table_status_filter_lists_every_status(env):
    c, settings = env
    add_job(settings, status=JobStatus.APPROVED, ext="ap")
    add_job(settings, status=JobStatus.APPLY_FAILED, ext="af")
    add_job(settings, status=JobStatus.REJECTED, ext="rj")
    html = c.get("/jobs/").data.decode()
    for st in JobStatus:
        assert f'<option value="{st.value}"' in html
    only = c.get("/jobs/?status=apply_failed").data.decode()
    assert "Role af" in only and "Role ap" not in only
    assert "1&ndash;1 of 1" in only


def test_jobs_table_score_filter_counts_in_sql(env):
    c, settings = env
    add_job(settings, ext="hi")
    html = c.get("/jobs/?score_min=90").data.decode()
    assert "0 results" in html
    html = c.get("/jobs/?score_min=50").data.decode()
    assert "1&ndash;1 of 1" in html


def test_bad_query_params_never_500(env):
    c, settings = env
    jid = add_job(settings)
    urls = [
        "/runs/?page=abc",
        "/runs/?page=-1&status=zzz",
        "/runs/?page=99999999999999999999",
        "/jobs/?page=abc&score_min=x&score_max=y&status=zzz&platform=nope",
        "/?min_score=abc&status=zzz&sort=zzz&platform=nope&after=garbage",
        "/queue/?n=abc",
        "/queue/?n=-5",
        "/applications/?status=zzz&page=abc",
        "/outreach/?tab=zzz&page=abc",
        "/analytics/?days=abc",
        "/settings/?x=1",
        f"/feed/{jid}/card?status=zzz",
    ]
    for url in urls:
        assert c.get(url).status_code < 500, url


def test_missing_job_and_run_are_404_not_500(env):
    c, _ = env
    for url in ("/jobs/999999", "/runs/999999", "/feed/999999/panel", "/nope"):
        resp = c.get(url)
        assert resp.status_code == 404, url
    html = c.get("/jobs/999999").data.decode()
    assert "Job not found" in html and "Back to Jobs" in html
    hx = c.get("/nope", headers={"HX-Request": "true"})
    assert hx.status_code == 404 and "alert" in hx.data.decode()


def test_job_detail_uses_responsive_grid(env):
    c, settings = env
    jid = add_job(settings)
    html = c.get(f"/jobs/{jid}").data.decode()
    assert 'class="detail-grid' in html and "380px" not in html


def test_detail_page_manual_actions_for_api_job(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED, opened=True)
    html = c.get(f"/jobs/{jid}").data.decode()
    assert "Mark applied" in html and "/queue/approve/" not in html


def test_detail_page_unopened_api_job_offers_open_and_apply(env):
    c, settings = env
    jid = add_job(settings, Platform.GREENHOUSE, JobStatus.QUEUED)
    html = c.get(f"/jobs/{jid}").data.decode()
    assert "Open &amp; apply" in html and "/queue/approve/" not in html


# ---- P2: polish ---------------------------------------------------------------


def test_jobs_nav_badge_shows_on_every_page(env):
    c, settings = env
    add_job(settings, status=JobStatus.QUEUED, ext="q1")
    add_job(settings, status=JobStatus.APPROVED, ext="q2")
    for url in ("/", "/queue/", "/runs/", "/settings/", "/analytics/", "/jobs/"):
        html = c.get(url).data.decode()
        assert '<span class="nav-badge">2<' in html, url


def test_no_nav_badge_when_nothing_queued(env):
    c, _ = env
    assert 'class="nav-badge"' not in c.get("/").data.decode()


def test_overview_title_and_single_nav_highlight(env):
    c, _ = env
    html = c.get("/overview").data.decode()
    assert "<h2>Overview</h2>" in html and "<h2>Dashboard</h2>" not in html
    active = [
        line
        for line in html.splitlines()
        if 'class="nav-link' in line and " active" in line
    ]
    assert len(active) == 1 and "/overview" in active[0]


def test_settings_provider_labels_and_form_labels(env):
    import re

    c, _ = env
    html = c.get("/settings/").data.decode()
    select = html.split('id="ai-provider-select"')[1].split("</select>")[0]
    assert "OpenRouter" in select and "Openrouter" not in select
    ids = set(re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([^"]+)"', html))
    fors = set(re.findall(r'<label\b[^>]*\bfor="([^"]+)"', html))
    controls = [
        m
        for m in re.findall(r"<(?:input|select|textarea)\b[^>]*>", html)
        if 'type="hidden"' not in m and 'type="checkbox"' not in m
    ]
    assert controls
    for tag in controls:
        cid = re.search(r'\bid="([^"]+)"', tag)
        assert "aria-label=" in tag or (
            cid and cid.group(1) in ids and cid.group(1) in fors
        ), tag


def test_font_preload_and_drawer_modal(env):
    c, _ = env
    html = c.get("/").data.decode()
    assert 'rel="preload" as="font"' in html and "hanken-grotesk-latin-400" in html
    assert 'aria-modal="true"' in html


def test_platform_chips_show_counts_and_dim_empty(env):
    c, settings = env
    add_job(settings, Platform.LINKEDIN)
    html = c.get("/").data.decode()
    assert 'id="chip-count-linkedin" data-n="1">1<' in html
    assert 'id="chip-count-dice" data-n="0"' in html
    assert "data-roving" in html


def test_queue_shows_total_and_pages(env):
    from job_agent.dashboard.routes.queue import QUEUE_PAGE

    c, settings = env
    session = get_session(settings)
    for i in range(QUEUE_PAGE + 7):
        session.add(
            Job(
                external_id=f"q{i}",
                platform=Platform.LINKEDIN,
                title=f"Q{i}",
                company="C",
                status=JobStatus.QUEUED,
            )
        )
    session.commit()
    session.close()
    html = c.get("/queue/").data.decode()
    assert f"Show more ({QUEUE_PAGE} of {QUEUE_PAGE + 7} shown)" in html
    more = c.get(f"/queue/?n={QUEUE_PAGE * 2}").data.decode()
    assert "Showing" not in more


def _app_for(settings, jid):
    session = get_session(settings)
    try:
        return session.query(Application).filter_by(job_id=jid).all()
    finally:
        session.close()


def test_mark_applied_creates_application_idempotently_and_undo_removes_it(env):
    c, settings = env
    jid = add_job(settings, Platform.LEVER, JobStatus.QUEUED)
    resp = c.post(f"/feed/{jid}/mark-applied")
    apps = _app_for(settings, jid)
    assert len(apps) == 1
    assert apps[0].status == ApplicationStatus.SUBMITTED
    assert apps[0].applied_at is not None
    # repeat is rejected (already applied) and creates no duplicate
    c.post(f"/feed/{jid}/mark-applied")
    assert len(_app_for(settings, jid)) == 1
    t = toast(resp)
    c.post(t["undo"]["url"], data={"status": "queued", "from": "applied"})
    assert _app_for(settings, jid) == []
    assert status_of(settings, jid) == JobStatus.QUEUED
    # re-mark after undo works again
    c.post(f"/feed/{jid}/mark-applied")
    assert len(_app_for(settings, jid)) == 1
    assert "Role x1" in c.get("/applications/").data.decode()
