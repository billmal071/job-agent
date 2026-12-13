"""Dogfood round 2: real totals, digest datetimes, guards, shared counts, nav."""

from __future__ import annotations

import re

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.dashboard.routes import actions
from job_agent.dashboard.routes.jobs import safe_back_url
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
def env(tmp_path, monkeypatch):
    reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "me.yaml").write_text("name: x\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings, profiles
    reset_engine()


def _job(session, i, status=JobStatus.QUEUED, platform=Platform.LINKEDIN, **kw):
    job = Job(
        external_id=f"j{i}",
        platform=platform,
        title=kw.pop("title", f"Role {i}"),
        company=kw.pop("company", f"Co{i}"),
        status=status,
        **kw,
    )
    session.add(job)
    session.flush()
    return job


def test_applications_and_overview_use_real_totals(env):
    c, settings, _ = env
    s = get_session(settings)
    for i in range(134):
        j = _job(s, i, JobStatus.APPLIED)
        st = ApplicationStatus.SUBMITTED if i < 12 else ApplicationStatus.FAILED
        s.add(Application(job_id=j.id, status=st))
    s.commit()
    s.close()

    ov = c.get("/overview").data.decode()
    assert ">134<" in ov  # applications card, not capped at 100
    assert "9%" in ov  # 12 of 134

    page1 = c.get("/applications/").data.decode()
    assert "134 applications on record" in page1
    assert page1.count('id="app-row-') == 50
    assert "Page 1 of 3" in page1
    page3 = c.get("/applications/?page=3").data.decode()
    assert page3.count('id="app-row-') == 34
    failed = c.get("/applications/?status=failed").data.decode()
    assert "122 failed of 134" in failed


def test_applications_filter_empty_state_has_clear_button(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1, JobStatus.APPLIED)
    s.add(Application(job_id=j.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    s.close()
    html = c.get("/applications/?status=failed").data.decode()
    assert "Clear filters" in html


def test_digest_endpoint_handles_naive_datetimes(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1, JobStatus.APPLIED)
    s.add(Application(job_id=j.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    s.close()
    resp = c.get("/analytics/digest")
    assert resp.status_code == 200
    assert resp.get_json()["stats"]["recent_applications"] == 1


def test_overview_followups_render_with_naive_dates(env):
    from datetime import datetime, timedelta, timezone

    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1, JobStatus.APPLIED)
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.SUBMITTED,
            applied_at=datetime.now(timezone.utc) - timedelta(days=9),
        )
    )
    s.commit()
    s.close()
    resp = c.get("/overview")
    assert resp.status_code == 200
    assert "9d" in resp.data.decode()


def test_apply_approved_requires_a_profile(env):
    c, _, profiles = env
    (profiles / "me.yaml").unlink()
    resp = c.post("/actions/apply-approved")
    assert resp.status_code == 400
    assert "No profile found" in resp.data.decode()
    # Overview disables every action button when there is no profile.
    html = c.get("/overview").data.decode()
    assert html.count('disabled title="No profile found"') == 3
    assert str(profiles) not in html


def test_overview_buttons_enabled_with_profile(env):
    c, _, _ = env
    assert 'disabled title="No profile found"' not in c.get("/overview").data.decode()


def test_shared_queue_counts_agree_everywhere(env):
    c, settings, _ = env
    s = get_session(settings)
    for i, st in enumerate(
        [
            JobStatus.QUEUED,
            JobStatus.QUEUED,
            JobStatus.APPROVED,
            JobStatus.AUTO_APPROVED,
        ]
    ):
        _job(s, i, st)
    s.commit()
    s.close()
    badge = c.get("/feed/nav-badge").data.decode()
    assert ">4<" in badge
    assert "<b>4</b> queued" in c.get("/").data.decode()
    assert "4 in your queue" in c.get("/queue/").data.decode()
    assert "4 in your queue" in c.get("/queue/summary/sub").data.decode()
    ov = c.get("/overview").data.decode()
    assert 'stat-value">4<' in ov
    # live hooks: strip, nav badge, queue header and Apply approved refresh on feedstats
    assert 'hx-trigger="feedstats from:body"' in c.get("/queue/").data.decode()
    assert c.get("/queue/summary/bogus").status_code == 404


def test_queue_approve_triggers_feedstats(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1)
    s.commit()
    jid = j.id
    s.close()
    resp = c.post(f"/queue/approve/{jid}")
    assert resp.headers.get("HX-Trigger") == "feedstats"
    assert "feedstats" in c.post("/queue/approve-all").headers["HX-Trigger"]


def test_queue_show_more_appends_next_page(env):
    c, settings, _ = env
    s = get_session(settings)
    for i in range(130):
        _job(s, i)
    s.commit()
    s.close()
    html = c.get("/queue/").data.decode()
    assert "Show more (100 of 130 shown)" in html
    part = c.get("/queue/?offset=100", headers={"HX-Request": "true"}).data.decode()
    assert part.count('class="job-card"') == 30
    assert "<html" not in part and "queue-more" not in part


def test_nav_active_state_per_page(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1)
    s.commit()
    jid = j.id
    s.close()

    def active(path):
        html = c.get(path).data.decode()
        return re.findall(r'<a class="nav-link[^"]*\bactive\b[^>]*>', html)

    assert len(active("/")) == 1 and 'href="/"' in active("/")[0]
    assert 'aria-current="page"' in active("/")[0]
    q = active("/queue/")
    assert len(q) == 1 and 'href="/queue"' in q[0] and 'aria-current="page"' in q[0]
    t = active("/jobs/")
    assert len(t) == 1 and 'href="/jobs"' in t[0]
    o = active("/outreach/")
    assert len(o) == 1 and 'href="/outreach"' in o[0]
    d = active(f"/jobs/{jid}")
    assert len(d) == 1 and 'href="/"' in d[0] and 'aria-current="true"' in d[0]
    assert 'aria-current="page"' in active("/applications/")[0]


def test_jobs_table_score_min_uses_percent_scale(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1)
    s.add(MatchResult(job_id=j.id, score=0.85, reasoning="r"))
    s.commit()
    s.close()
    assert "Role 1" in c.get("/jobs/?score_min=80").data.decode()
    assert "Role 1" not in c.get("/jobs/?score_min=90").data.decode()
    empty = c.get("/jobs/?score_min=90").data.decode()
    assert "Clear filters" in empty


def test_safe_back_url_only_same_origin_lists():
    assert safe_back_url("/?status=queued&q=x") == "/?status=queued&q=x"
    assert safe_back_url("/jobs/?page=2") == "/jobs/?page=2"
    assert safe_back_url("http://localhost:5000/queue/", "localhost:5000") == "/queue/"
    for bad in (
        "//evil.com",
        "https://evil.com/",
        "http://evil.com/?x=/",
        "/\\evil.com",
        "javascript:alert(1)",
        "/settings",
        "/jobs/5",
        "",
        None,
    ):
        assert safe_back_url(bad, "localhost:5000") is None
    assert safe_back_url("http://other:1/queue/", "localhost:5000") is None


def test_detail_has_single_jobs_breadcrumb_back(env):
    c, settings, _ = env
    s = get_session(settings)
    j = _job(s, 1)
    s.commit()
    jid = j.id
    s.close()
    html = c.get(
        f"/jobs/{jid}", headers={"Referer": "http://localhost/?status=queued&q=a"}
    ).data.decode()
    assert 'href="/?status=queued&amp;q=a" class="back-link">&larr; Jobs' in html
    assert "history.back" not in html and "bi-arrow-left" not in html
    evil = c.get(f"/jobs/{jid}?back=//evil.com").data.decode()
    assert 'href="/" class="back-link"' in evil
    ok = c.get(f"/jobs/{jid}?back=/queue/%3Fn%3D200").data.decode()
    assert 'href="/queue/?n=200" class="back-link"' in ok


def test_feed_empty_states_and_chip_counts(env):
    c, settings, _ = env
    html = c.get("/").data.decode()
    assert "No jobs yet" in html
    s = get_session(settings)
    _job(s, 1, JobStatus.APPLIED)
    _job(s, 2, JobStatus.QUEUED, Platform.INDEED)
    s.commit()
    s.close()
    filtered = c.get("/?q=zzz").data.decode()
    assert "No jobs match these filters" in filtered and "Clear filters" in filtered
    # chip counts follow the status view; fragments refresh them out of band
    review = c.get("/").data.decode()
    assert 'id="chip-count-linkedin" data-n="0"' in review
    assert 'id="chip-count-indeed" data-n="1"' in review
    frag = c.get(
        "/?status=applied", headers={"HX-Request": "true", "HX-Target": "feed-results"}
    ).data.decode()
    assert 'id="chip-count-linkedin" data-n="1" hx-swap-oob="true"' in frag
    assert 'id="chip-count-indeed" data-n="0" hx-swap-oob="true"' in frag


def test_long_unbroken_text_wraps_in_css():
    import pathlib

    css = (
        pathlib.Path(actions.__file__).parents[1] / "static" / "css" / "feed.css"
    ).read_text()
    assert "overflow-wrap: anywhere" in css and ".job-company" in css
    assert "-webkit-line-clamp: 3" in css
