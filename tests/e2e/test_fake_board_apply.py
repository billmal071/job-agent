"""End-to-end Apply Approved against the offline fake board.

Runs the real ``apply_approved`` (claims, apply attempt, ExternalATSApplicator
form filling and submit, outcome recording, run history) with only the
platform driver, browser opener and AI document writers swapped for offline
stand-ins. Nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from job_agent.config import Settings  # noqa: E402
from job_agent.db.models import (  # noqa: E402
    AgentRun,
    Application,
    ApplicationStatus,
    Base,
    Job,
    JobStatus,
    Platform,
    RunStatus,
)
from job_agent.db.repository import CredentialRepository  # noqa: E402
from job_agent.db.session import get_engine, get_session, reset_engine  # noqa: E402
from tests.e2e.fake_board import FakeBoard, install  # noqa: E402
from tests.e2e.fake_board.driver import (  # noqa: E402
    FakeBoardDriver,
    default_browsers_path,
)


def in_thread(fn, *args, **kwargs):
    """Run ``fn`` in a fresh thread: the Sync API refuses a thread whose
    asyncio loop is already running (the dashboard browser fixture's)."""
    import threading

    out: dict = {}

    def target():
        try:
            out["value"] = fn(*args, **kwargs)
        except BaseException as e:  # re-raised in the caller
            out["error"] = e

    t = threading.Thread(target=target)
    t.start()
    t.join(timeout=300)
    assert not t.is_alive(), "timed out"
    if "error" in out:
        raise out["error"]
    return out.get("value")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    # Browsers are found under the real home; HOME then moves for the data
    # dir and fernet key.
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH",
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        or str(default_browsers_path(Path.home())),
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    reset_engine()
    profile = tmp_path / "me.yaml"
    profile.write_text("name: Me\nskills:\n  required: [python]\n")
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'e2e.db'}",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    try:
        in_thread(lambda: FakeBoardDriver().close())  # Chromium available?
    except Exception as e:
        pytest.skip(f"Chromium unavailable: {e}")
    drivers = install(monkeypatch.setattr)
    with FakeBoard() as board:
        yield settings, str(profile), board, drivers
    reset_engine()


def _seed(settings, board, *, jobs, credential=True):
    from job_agent.utils.crypto import encrypt

    s = get_session(settings)
    if credential:
        CredentialRepository(s).upsert(Platform.DICE, "me@example.com", encrypt("x"))
    ids = []
    for ext, title, path in jobs:
        url = board.job_url(ext, title) if path is None else f"{board.url}{path}"
        job = Job(
            external_id=ext,
            platform=Platform.DICE,
            title=title,
            company=f"Co {ext}",
            url=url,
            status=JobStatus.APPROVED,
            profile_name="me",
            description="Python role",
        )
        s.add(job)
        s.flush()
        ids.append(job.id)
    s.commit()
    s.close()
    return ids


def test_apply_approved_submits_the_form_and_records_everything(env):
    from job_agent.orchestrator.pipeline import apply_approved

    settings, profile, board, drivers = env
    (jid,) = _seed(settings, board, jobs=[("j1", "Backend Engineer", None)])

    stats = in_thread(apply_approved, settings, profile)

    assert stats["applied"] == 1 and stats["failed"] == 0
    assert len(board.submissions) == 1
    sub = board.submissions[0]
    assert sub.job_id == "j1"
    assert sub.fields["full_name"] == "Test Candidate"
    assert sub.fields["email"] == "candidate@example.com"
    assert sub.fields["years"] == "3-5"
    name, data = sub.files["resume"]
    assert name.endswith(".pdf") and data.startswith(b"%PDF")
    assert drivers and drivers[0].logged_in_as == "me@example.com"

    s = get_session(settings)
    job = s.get(Job, jid)
    assert job.status == JobStatus.APPLIED
    app = s.query(Application).filter_by(job_id=jid).one()
    assert app.status == ApplicationStatus.SUBMITTED
    run = s.query(AgentRun).one()
    assert run.kind == "apply_approved"
    assert run.status == RunStatus.COMPLETED
    assert run.jobs_applied == 1 and not run.dry_run
    assert run.profile_name == profile
    s.close()


def test_rejected_submission_is_a_failed_run_and_job_stays_retryable(env):
    from job_agent.orchestrator.pipeline import apply_approved

    settings, profile, board, _ = env
    board.reject = True
    (jid,) = _seed(settings, board, jobs=[("j2", "Data Engineer", None)])

    stats = in_thread(apply_approved, settings, profile)

    assert stats["applied"] == 0 and stats["failed"] == 1
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.APPLY_FAILED
    run = s.query(AgentRun).one()
    assert run.status == RunStatus.FAILED
    assert "1 application failed" in run.error_message
    s.close()


def test_closed_posting_fails_without_submitting(env):
    from job_agent.orchestrator.pipeline import apply_approved

    settings, profile, board, _ = env
    _seed(settings, board, jobs=[("j3", "Closed Role", "/closed/j3")])

    stats = in_thread(apply_approved, settings, profile)

    assert stats["failed"] == 1
    assert board.submissions == []


def test_missing_login_is_reported_not_silently_dropped(env):
    from job_agent.orchestrator.pipeline import apply_approved

    settings, profile, board, drivers = env
    _seed(settings, board, jobs=[("j4", "Role", None)], credential=False)

    stats = in_thread(apply_approved, settings, profile)

    assert stats["not_tried"] == 1
    assert any("no saved login for Dice" in n for n in stats["notes"])
    assert drivers == [] and board.submissions == []
    s = get_session(settings)
    run = s.query(AgentRun).one()
    assert run.status == RunStatus.COMPLETED
    assert run.error_message.startswith("Completed with 1 warning")
    s.close()


def test_dry_run_submits_nothing_and_is_labelled(env):
    from job_agent.orchestrator.pipeline import apply_approved

    settings, profile, board, _ = env
    settings.agent.dry_run = True
    (jid,) = _seed(settings, board, jobs=[("j5", "Role", None)])

    stats = in_thread(apply_approved, settings, profile)

    assert stats["dry_run"] and stats["applied"] == 1
    assert board.submissions == []
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.APPROVED
    run = s.query(AgentRun).one()
    assert run.dry_run and run.kind == "apply_approved"
    s.close()


def test_driver_refuses_non_loopback_urls():
    from tests.e2e.fake_board.driver import _require_loopback

    _require_loopback("http://127.0.0.1:1/jobs/x")
    _require_loopback("http://localhost:1/jobs/x")
    for url in ("https://www.dice.com/job/1", "http://10.0.0.1/x", "http://evil/x"):
        with pytest.raises(RuntimeError):
            _require_loopback(url)


def test_driver_blocks_requests_that_leave_loopback(env):
    _, _, board, _ = env

    def visit():
        driver = FakeBoardDriver()
        try:
            with pytest.raises(Exception):
                driver.page.goto(f"{board.url}/redirect-out")
            assert not driver.page.url.startswith("http://example.com")
        finally:
            driver.close()
            driver.close()  # idempotent

    in_thread(visit)


def test_claim_error_counts_the_job_as_not_tried_and_closes_the_browser(
    env, monkeypatch
):
    from job_agent.orchestrator import pipeline

    settings, profile, board, drivers = env
    _seed(settings, board, jobs=[("j6", "Role", None)])

    def broken_claim(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(pipeline, "_begin_attempt", broken_claim)
    stats = in_thread(pipeline.apply_approved, settings, profile)

    assert stats["not_tried"] == 1
    assert any("database is locked" in n for n in stats["notes"])
    assert drivers and drivers[0]._closed
    assert board.submissions == []
