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


def test_apply_does_not_downgrade_applied(client):
    c, settings = client
    session = get_session(settings)
    session.get(Job, 1).status = JobStatus.APPLIED
    session.commit()
    session.close()
    assert c.post("/feed/1/apply").status_code == 409
    session = get_session(settings)
    assert session.get(Job, 1).status == JobStatus.APPLIED
    session.close()


def test_skip_does_not_downgrade_applied(client):
    c, settings = client
    session = get_session(settings)
    session.get(Job, 1).status = JobStatus.APPLIED
    session.commit()
    session.close()
    assert c.post("/feed/1/skip").status_code == 409
    session = get_session(settings)
    assert session.get(Job, 1).status == JobStatus.APPLIED
    session.close()


def test_queued_stat_includes_auto_approved(client):
    c, settings = client
    session = get_session(settings)
    session.get(Job, 1).status = JobStatus.AUTO_APPROVED
    session.commit()
    session.close()
    from job_agent.dashboard.routes.feed import _stats

    session = get_session(settings)
    assert _stats(session)["queued"] == 1
    session.close()


@pytest.mark.parametrize("sort", ["score", "newest", "company"])
def test_cursor_paging_survives_removed_cards(client, sort, monkeypatch):
    from job_agent.dashboard.routes import feed as feed_mod

    c, settings = client
    monkeypatch.setattr(feed_mod, "PER_PAGE", 2)
    session = get_session(settings)
    for i in range(3, 8):
        job = Job(
            external_id=f"f{i}",
            platform=Platform.LINKEDIN,
            title=f"Role {i}",
            company=f"Co{i}",
            status=JobStatus.MATCHED,
        )
        session.add(job)
        session.flush()
        session.add(MatchResult(job_id=job.id, score=0.5, reasoning="x"))
    session.commit()
    session.close()

    import re

    seen: list[str] = []
    url = f"/?sort={sort}"
    while True:
        html = _hx(c, url)
        titles = re.findall(r"Role \d", html)
        titles = list(dict.fromkeys(titles))
        seen += titles
        # Simulate the user skipping every card just rendered.
        for t in titles:
            c.post(f"/feed/{int(t[-1]) + 1}/skip")
        m = re.search(r'hx-get="([^"]*after=[^"]*)"', html)
        if not m:
            break
        url = m.group(1).replace("&amp;", "&")
    assert sorted(seen) == sorted(f"Role {i}" for i in range(8))


def test_platform_display_names():
    from job_agent.dashboard.routes.feed import _platform_name

    assert _platform_name(Platform.LINKEDIN) == "LinkedIn"
    assert _platform_name(Platform.ZIPRECRUITER) == "ZipRecruiter"
    assert _platform_name("wellfound") == "Wellfound"
    assert _platform_name("other") == "Other"
    # Every platform has an explicit display name (no .title() fallback).
    from job_agent.dashboard.routes.feed import PLATFORM_NAMES

    assert {p.value for p in Platform} <= set(PLATFORM_NAMES)
    assert _platform_name(Platform.WEWORKREMOTELY) == "We Work Remotely"
    assert _platform_name(Platform.REMOTEOK) == "RemoteOK"


def test_every_platform_has_badge_css():
    from pathlib import Path

    import job_agent.dashboard as d

    css = (Path(d.__file__).parent / "static/css/feed.css").read_text()
    for p in Platform:
        assert f".plat-{p.value}" in css


def test_remote_tag_not_duplicated():
    from job_agent.dashboard.routes.feed import _show_remote_tag

    assert not _show_remote_tag(Job(remote=True, location="Remote - US"))
    assert not _show_remote_tag(Job(remote=False, location="Berlin"))
    assert _show_remote_tag(Job(remote=True, location="Berlin"))
    assert _show_remote_tag(Job(remote=True, location=None))


def test_transition_status_is_compare_and_set(client):
    _, settings = client
    from job_agent.db.repository import JobRepository

    session = get_session(settings)
    repo = JobRepository(session)
    session.get(Job, 1).status = JobStatus.APPLIED
    session.commit()
    assert not repo.transition_status(
        1, JobStatus.SKIPPED, frozenset({JobStatus.APPROVED})
    )
    session.expire_all()
    assert session.get(Job, 1).status == JobStatus.APPLIED
    assert repo.transition_status(1, JobStatus.SKIPPED, frozenset({JobStatus.APPLIED}))
    session.commit()
    session.close()


def test_skip_loses_race_with_apply_worker(client, monkeypatch):
    """Status flips to APPLIED between the read and the write: skip must 409."""
    c, settings = client
    from job_agent.db.repository import JobRepository

    orig = JobRepository.get_by_id

    def racing_get(self, job_id):
        job = orig(self, job_id)
        other = get_session(settings)
        other.get(Job, job_id).status = JobStatus.APPLIED
        other.commit()
        other.close()
        return job

    monkeypatch.setattr(JobRepository, "get_by_id", racing_get)
    assert c.post("/feed/1/skip").status_code == 409
    monkeypatch.undo()
    session = get_session(settings)
    assert session.get(Job, 1).status == JobStatus.APPLIED
    session.close()


def _set_status(settings, job_id, status):
    session = get_session(settings)
    session.get(Job, job_id).status = status
    session.commit()
    session.close()


def test_card_actions_disabled_when_server_would_409(client):
    import re

    c, settings = client
    _set_status(settings, 1, JobStatus.APPROVED)
    _set_status(settings, 2, JobStatus.APPLIED)
    html = _hx(c, "/?status=all")
    cards = re.split(r'<li class="job-card"', html)[1:]
    by_id = {re.search(r'data-job-id="(\d+)"', x).group(1): x for x in cards}

    def disabled(card, cls):
        return bool(re.search(rf'act-{cls}"[^>]*\sdisabled', card))

    assert disabled(by_id["1"], "apply") and not disabled(by_id["1"], "skip")
    # Nothing left to do on an applied job: dead buttons are hidden, not greyed.
    assert "act-apply" not in by_id["2"] and "act-skip" not in by_id["2"]
    assert not disabled(by_id["3"], "apply") and not disabled(by_id["3"], "skip")
    assert 'data-keep-apply="1"' in by_id["3"]


def test_card_keep_flags_follow_filter(client):
    c, _ = client
    html = _hx(c, "/?status=review")
    assert 'data-keep-apply="0"' in html and 'data-keep-skip="0"' in html
    assert 'data-saved-view="1"' not in html


def test_panel_actions_disabled_when_not_actionable(client):
    c, settings = client
    _set_status(settings, 1, JobStatus.APPLIED)
    html = c.get("/feed/1/panel").data.decode()
    assert html.count(" disabled") == 0 and "data-job-action" not in html
    assert " disabled" not in c.get("/feed/3/panel").data.decode()


def test_saved_view_cards_marked(client):
    c, _ = client
    c.post("/feed/1/save")
    assert 'data-saved-view="1"' in _hx(c, "/?bookmarked=1&status=all")


def _add_api_job(settings, ext="a1", status=JobStatus.MATCHED):
    session = get_session(settings)
    job = Job(
        external_id=ext,
        platform=Platform.GREENHOUSE,
        title="API Role",
        company="ApiCo",
        url="https://boards.greenhouse.io/x/jobs/1",
        status=status,
    )
    session.add(job)
    session.commit()
    jid = job.id
    session.close()
    return jid


def test_api_job_apply_opens_posting_and_queues(client):
    c, settings = client
    jid = _add_api_job(settings)
    html = c.get("/?status=all").data.decode()
    assert "Open &amp; apply" in html
    assert 'data-open-url="https://boards.greenhouse.io/x/jobs/1"' in html
    panel = c.get(f"/feed/{jid}/panel").data.decode()
    assert "Open &amp; apply" in panel and "data-open-url" in panel

    resp = c.post(f"/feed/{jid}/apply")
    assert resp.status_code == 200
    assert "manual apply" in resp.headers["HX-Trigger"]
    session = get_session(settings)
    assert session.get(Job, jid).status == JobStatus.QUEUED  # never APPROVED
    session.close()
    # still actionable: no dead end
    assert c.post(f"/feed/{jid}/apply").status_code == 200


def test_browser_job_apply_has_no_open_url(client):
    c, _ = client
    html = c.get("/").data.decode()
    assert "data-open-url" not in html
    assert "Open &amp; apply" not in html


def test_jobs_page_platform_select_data_driven(client):
    c, _ = client
    html = c.get("/jobs/").data.decode()
    for p in Platform:
        assert f'<option value="{p.value}"' in html


def test_settings_lists_api_sources(client):
    c, _ = client
    html = c.get("/settings/").data.decode()
    assert "API Job Sources" in html
    assert "We Work Remotely" in html
    assert "remote-programming-jobs" in html


def test_legacy_match_error_rows_sort_last_and_fail_min_score(client):
    c, settings = client
    session = get_session(settings)
    job = Job(
        external_id="legacy",
        platform=Platform.LINKEDIN,
        title="Legacy Err",
        company="ZCo",
        status=JobStatus.MATCHED,
    )
    session.add(job)
    session.flush()
    session.add(MatchResult(job_id=job.id, score=0.5, red_flags='["match_error"]'))
    session.commit()
    session.close()

    html = c.get("/").data.decode()
    assert html.index("Role 1") < html.index("Legacy Err")
    assert "Not scored" in html
    assert "Legacy Err" not in _hx(c, "/?min_score=40")
    assert "Role 1" in _hx(c, "/?min_score=40")
