"""Tests for dashboard UX polish: profile default, progress, undo, queue, dates."""

from __future__ import annotations

import json

import contextlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from job_agent.config import Settings
from job_agent.dashboard import tasks as tasks_mod
from job_agent.dashboard.app import create_app
from job_agent.dashboard.routes import actions
from job_agent.dashboard.routes.feed import _reltime, _timeago
from job_agent.db.models import (
    AgentRun,
    Base,
    Job,
    JobStatus,
    MatchResult,
    Platform,
    RunStatus,
)
from job_agent.db.repository import AgentRunRepository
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
    session = get_session(settings)
    statuses = [
        JobStatus.QUEUED,
        JobStatus.APPROVED,
        JobStatus.AUTO_APPROVED,
        JobStatus.MATCHED,
    ]
    for i, st in enumerate(statuses):
        job = Job(
            external_id=f"u{i}",
            platform=Platform.LINKEDIN,
            title=f"Role {i}",
            company=f"Co{i}",
            status=st,
        )
        session.add(job)
        session.flush()
        session.add(MatchResult(job_id=job.id, score=0.5 + i / 10, reasoning="r"))
    session.commit()
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    for name in ("aaa.yaml", "zzz.yaml", "example.yaml"):
        (profiles / name).write_text("name: x\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    reset_engine()


def _status(settings, job_id):
    s = get_session(settings)
    try:
        return s.get(Job, job_id).status
    finally:
        s.close()


def test_default_profile_is_last_used(env):
    _, settings = env
    assert actions.default_profile_name(settings) == "aaa.yaml"
    s = get_session(settings)
    s.add(AgentRun(profile_name="config/profiles/zzz.yaml"))
    s.commit()
    s.close()
    assert actions.default_profile_name(settings) == "zzz.yaml"
    assert actions._resolve_profile_path(None, settings).endswith("zzz.yaml")
    assert actions._resolve_profile_path("aaa.yaml", settings).endswith("aaa.yaml")


def test_feed_has_profile_selector_with_default(env):
    c, settings = env
    s = get_session(settings)
    s.add(AgentRun(profile_name="x/zzz.yaml"))
    s.commit()
    s.close()
    html = c.get("/").data.decode()
    assert 'id="run-profile"' in html
    assert '<option value="zzz.yaml" selected>' in html
    assert "example" not in html.split('id="run-profile"')[1].split("</select>")[0]


def test_discover_only_passes_selected_profile(env):
    c, _ = env
    with (
        patch("job_agent.dashboard.routes.actions.task_runner") as runner,
        patch("job_agent.orchestrator.engine.OrchestratorEngine") as engine,
    ):
        runner.run.return_value = "tid"
        c.post("/actions/discover-only", data={"profile": "zzz.yaml"})
    args = runner.run.call_args
    assert args.args[2].endswith("zzz.yaml")
    assert args.kwargs["discover_only"] is True
    assert args.kwargs["on_progress"] is runner.report
    assert engine.called


def test_status_renders_platform_progress_and_warning():
    html = actions._render_status(
        {
            "task_id": "t",
            "name": "Search Only",
            "status": "running",
            "progress": {
                "platforms": {"linkedin": "searching for jobs", "indeed": "waiting"},
                "warnings": ["Camoufox is not downloaded"],
            },
        }
    )
    assert "Linkedin" in html and "searching for jobs" in html
    assert "Camoufox is not downloaded" in html


def test_task_runner_report_updates_current_task():
    runner = tasks_mod.TaskRunner()
    seen = {}

    def work():
        runner.report({"phase": "p1"})
        seen["ok"] = True

    tid = runner.run("x", work)
    for _ in range(100):
        if runner.get_status(tid)["status"] != "running":
            break
        import time

        time.sleep(0.01)
    assert seen["ok"]
    runner.report({"phase": "ignored"})  # no current task on this thread: no-op


def test_orphaned_running_runs_marked_failed(env):
    _, settings = env
    s = get_session(settings)
    s.add(AgentRun(status=RunStatus.RUNNING))
    s.add(AgentRun(status=RunStatus.COMPLETED))
    s.commit()
    assert AgentRunRepository(s).mark_orphaned_running() == 1
    s.commit()
    rows = {r.status for r in s.query(AgentRun).all()}
    assert RunStatus.RUNNING not in rows and RunStatus.FAILED in rows
    s.close()
    # create_app runs the same cleanup at startup
    s = get_session(settings)
    s.add(
        AgentRun(
            status=RunStatus.RUNNING,
            started_at=datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(hours=13),
        )
    )
    s.add(AgentRun(status=RunStatus.RUNNING))  # recent: spared
    s.commit()
    s.close()
    create_app(settings)
    s = get_session(settings)
    assert s.query(AgentRun).filter(AgentRun.status == RunStatus.RUNNING).count() == 1
    s.close()


@contextlib.contextmanager
def _fake_camoufox(**kw):
    """Inject a fake camoufox.pkgman so tests don't depend on the package."""
    pkgman = MagicMock(camoufox_path=MagicMock(**kw))
    pkg = MagicMock(pkgman=pkgman)
    with patch.dict(sys.modules, {"camoufox": pkg, "camoufox.pkgman": pkgman}):
        yield


def test_camoufox_missing_falls_back_to_playwright(settings):
    from job_agent.browser.manager import BrowserManager

    mgr = BrowserManager(settings, use_camoufox=True)
    with _fake_camoufox(side_effect=FileNotFoundError):
        assert mgr._camoufox_cached() is False
    assert mgr._use_camoufox is False
    assert "Camoufox" in mgr.fallback_notice


def test_camoufox_cached_does_not_fall_back(settings):
    from job_agent.browser.manager import BrowserManager

    mgr = BrowserManager(settings, use_camoufox=True)
    with _fake_camoufox(return_value=MagicMock()):
        assert mgr._camoufox_cached() is True
    assert mgr.fallback_notice == ""


def test_apply_toast_offers_undo_and_undo_restores(env):
    c, settings = env
    s = get_session(settings)
    queued = s.query(Job).filter(Job.status == JobStatus.QUEUED).one().id
    s.close()
    resp = c.post(f"/feed/{queued}/apply")
    assert resp.status_code == 200
    import json

    toast = json.loads(resp.headers["HX-Trigger"])["toast"]
    token = toast["undo"].pop("token")
    toast["undo"].pop("clear_owner", None)  # blank owner handed to the profile
    assert toast["undo"] == {
        "url": f"/feed/{queued}/undo",
        "status": "queued",
        "from": "approved",
    }
    assert _status(settings, queued) == JobStatus.APPROVED
    resp = c.post(
        f"/feed/{queued}/undo",
        data={"status": "queued", "from": "approved", "token": token},
    )
    assert resp.status_code == 200
    assert _status(settings, queued) == JobStatus.QUEUED


def test_undo_refuses_when_state_changed(env):
    c, settings = env
    s = get_session(settings)
    applied = Job(
        external_id="done",
        platform=Platform.DICE,
        title="t",
        company="c",
        status=JobStatus.APPLIED,
    )
    s.add(applied)
    s.commit()
    jid = applied.id
    s.close()
    resp = c.post(
        f"/feed/{jid}/undo",
        data={"status": "queued", "from": "approved", "token": "2020-01-01T00:00:00"},
    )
    assert resp.status_code == 409
    assert _status(settings, jid) == JobStatus.APPLIED
    # bogus values rejected
    assert (
        c.post(
            f"/feed/{jid}/undo",
            data={
                "status": "applied",
                "from": "approved",
                "token": "2020-01-01T00:00:00",
            },
        ).status_code
        == 400
    )
    assert (
        c.post(
            f"/feed/{jid}/undo",
            data={
                "status": "queued",
                "from": "applied",
                "token": "2020-01-01T00:00:00",
            },
        ).status_code
        == 400
    )


def test_skip_undo_restores_approved(env):
    c, settings = env
    s = get_session(settings)
    jid = s.query(Job).filter(Job.status == JobStatus.APPROVED).one().id
    s.close()
    skip = c.post(f"/feed/{jid}/skip")
    assert skip.status_code == 200
    assert _status(settings, jid) == JobStatus.SKIPPED
    c.post(
        f"/feed/{jid}/undo",
        data={
            "status": "approved",
            "from": "skipped",
            "token": json.loads(skip.headers["HX-Trigger"])["toast"]["undo"]["token"],
        },
    )
    assert _status(settings, jid) == JobStatus.APPROVED


def test_apply_approved_button_and_labels(env):
    c, _ = env
    html = c.get("/").data.decode()
    # the unowned auto-approved job is not adoptable: only the approved one counts
    assert "Apply approved (1)" in html
    assert "hx-confirm" in html
    assert "Approve for apply" in html
    assert 'id="apply-approved-wrap"' in html
    assert "Apply approved (1)" in c.get("/feed/approved-action").data.decode()


def test_queue_count_matches_feed_queued_stat(env):
    c, _ = env
    feed = c.get("/").data.decode()
    # 3 jobs are in the queued group (queued, approved, auto_approved)
    assert '<span class="summary-item"><b>3</b> queued</span>' in feed
    q = c.get("/queue/").data.decode()
    assert "3 in your queue" in q and "Same count as" not in q
    assert q.count('<li class="job-card"') == 3
    assert "Role 3" not in q  # MATCHED job is not queued


def test_relative_dates_consistent_with_absolute_title():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert _timeago(now - timedelta(days=14)) == "14d ago"
    assert _timeago(now - timedelta(days=75)) == "2mo ago"
    assert _timeago(now - timedelta(days=800)) == "2y ago"
    html = str(_reltime(datetime(2026, 9, 5, 14, 30)))
    assert 'title="Sep 05, 2026 14:30 UTC"' in html
    assert "<time" in html
    assert str(_reltime(None)).count("-") >= 1


def test_orphaned_run_does_not_get_a_months_long_duration(env):
    _, settings = env
    s = get_session(settings)
    long_ago = datetime.now(timezone.utc) - timedelta(days=150)
    s.add(AgentRun(status=RunStatus.RUNNING, started_at=long_ago))
    s.commit()
    AgentRunRepository(s).mark_orphaned_running()
    s.commit()
    run = s.query(AgentRun).filter(AgentRun.status == RunStatus.FAILED).one()
    assert run.finished_at == run.started_at
    s.close()


def test_score_distribution_buckets_use_percentages(env):
    c, _ = env
    data = c.get("/analytics/data/scores").get_json()
    # fixture scores are 0.5, 0.6, 0.7, 0.8: they must not all land in 0-10
    assert data["distribution"]["0-10"] == 0
    assert data["distribution"]["50-60"] == 1
    assert data["distribution"]["80-90"] == 1


def test_run_exclusive_admits_only_one_running_task():
    import threading

    runner = tasks_mod.TaskRunner()
    gate = threading.Event()
    first, started1 = runner.run_exclusive("Apply Approved", gate.wait)
    second, started2 = runner.run_exclusive("Apply Approved", gate.wait)
    assert started1 and not started2 and second == first
    gate.set()


def test_apply_approved_rejection_keeps_polling_existing_task(env):
    c, _ = env
    with patch("job_agent.dashboard.routes.actions.task_runner") as runner:
        runner.run_exclusive.return_value = ("existing", False)
        runner.get_status.return_value = None
        html = c.post("/actions/apply-approved").data.decode()
    assert "/actions/status/existing" in html and "every 2s" in html


def test_terminal_status_keeps_warnings():
    for status in ("completed", "failed"):
        html = actions._render_status(
            {
                "task_id": "t",
                "name": "X",
                "status": status,
                "result": {},
                "error": "boom",
                "progress": {"warnings": ["heads up"]},
            }
        )
        assert "heads up" in html
