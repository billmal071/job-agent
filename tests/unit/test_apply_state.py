"""Apply-attempt state machine (db/apply_state.py) and its callers."""

from __future__ import annotations

import random
from pathlib import Path
from datetime import timedelta

import pytest

from job_agent.config import Settings
from job_agent.db import apply_state
from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Job,
    JobStatus,
)
from job_agent.db.repository import JobRepository
from job_agent.db.session import (
    get_session,
    init_db,
    reset_engine,
    schema_needs_migration,
)
from job_agent.orchestrator import pipeline
from tests.unit.test_profile_ids import (
    _dash_env,
    _job,
    _patch_apply_env,
    _profiles,
)

A = JobStatus.APPROVED


@pytest.fixture
def db(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'a.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s, settings, tmp_path
    s.close()
    reset_engine()


def _approved(s, owner="", n=1):
    s.add_all([_job(i, owner, A) for i in range(1, n + 1)])
    s.commit()
    return s.query(Job).order_by(Job.id).all()


def _claim(s, job, profile="alice", **kw):
    s.refresh(job)
    return apply_state.claim(
        s,
        job.id,
        expected_owner=apply_state.effective_owner(job, kw.get("now")),
        profile_id=profile,
        **kw,
    )


def _post_retry(client, settings, app_id, **extra):
    """POST Retry with the revision the reviewer's page would carry."""
    other = get_session(settings)
    try:
        rev = other.get(Application, app_id).updated_at.isoformat()
    finally:
        other.close()
    return client.post(f"/applications/retry/{app_id}", data={"rev": rev, **extra})


def _row(settings, job_id):
    other = get_session(settings)
    try:
        j = other.get(Job, job_id)
        return {
            "status": j.status,
            "owner": j.profile_name,
            "attempt": j.apply_attempt_id,
            "adopted": bool(j.apply_attempt_adopted),
        }
    finally:
        other.close()


# ---- operations ------------------------------------------------------------


def test_claim_is_conditional_and_adopts_blank_owner(db):
    s, settings, _ = db
    j1, j2, j3 = _approved(s, "", 3)
    j2.status = JobStatus.MATCHED
    j3.profile_name = "bob"
    s.commit()
    # an owner other than the one selected is refused (never a takeover)
    assert apply_state.claim(s, j1.id, expected_owner="bob", profile_id="alice") is None
    at = _claim(s, j1)
    assert at and at.adopted
    assert _row(settings, j1.id)["owner"] == "alice"
    assert _claim(s, j2) is None  # not approved
    # j3 is owned by bob: a worker that expects it blank is refused
    assert (
        apply_state.claim(
            s,
            j3.id,
            expected_owner="",
            profile_id="alice",
        )
        is None
    )


def test_one_live_attempt_and_lapsed_attempt_is_replaced(db):
    s, settings, _ = db
    (j,) = _approved(s)
    a1 = _claim(s, j)
    assert a1 is not None
    assert _claim(s, j) is None  # live attempt blocks a second claim
    later = apply_state._now() + timedelta(hours=1)
    # lease lapsed: a fresh selection may replace it, with a fresh lease
    a2 = _claim(s, j, "bob", now=later)
    assert a2 and a2.attempt_id != a1.attempt_id
    assert a2.adopted  # the lapsed adopting attempt counted as blank
    assert _row(settings, j.id)["owner"] == "bob"
    # the replaced attempt can neither extend nor record anything
    assert apply_state.heartbeat(s, a1) is False
    assert apply_state.finish(s, a1, success=True) is False
    assert _row(settings, j.id)["status"] == A
    assert s.query(Application).count() == 0


def test_claim_keeps_updated_at_so_undo_token_stays_valid(db):
    s, _, _ = db
    (j,) = _approved(s)
    before = j.updated_at
    assert _claim(s, j)
    s.refresh(j)
    assert j.updated_at == before


def test_finish_records_outcome_atomically_and_only_for_current_attempt(db):
    s, settings, _ = db
    j1, j2 = _approved(s, "", 2)
    a = _claim(s, j1)
    assert apply_state.finish(s, a, success=True, resume_path="r.pdf") is True
    row = _row(settings, j1.id)
    assert row["status"] == JobStatus.APPLIED and row["attempt"] is None
    assert row["owner"] == "alice"  # success keeps the adopted owner
    app = s.query(Application).filter_by(job_id=j1.id).one()
    assert app.status == ApplicationStatus.SUBMITTED and app.resume_path == "r.pdf"
    # failure hands an adopted owner back
    b = _claim(s, j2)
    assert apply_state.finish(s, b, success=False, error="no") is True
    row = _row(settings, j2.id)
    assert row["status"] == JobStatus.APPLY_FAILED and row["owner"] == ""
    assert s.query(Application).filter_by(job_id=j2.id).one().error_message == "no"


def test_release_returns_job_to_the_shared_queue(db):
    s, settings, _ = db
    (j,) = _approved(s)
    a = _claim(s, j)
    assert apply_state.release(s, a) is True
    row = _row(settings, j.id)
    assert row == {"status": A, "owner": "", "attempt": None, "adopted": False}
    assert apply_state.release(s, a) is False  # already gone


def test_release_expired_restores_an_adopted_owner(db):
    s, settings, _ = db
    (j,) = _approved(s)
    assert _claim(s, j)
    far = apply_state._now() + timedelta(hours=2)
    assert apply_state.release_expired(s, now=far) == 1
    assert _row(settings, j.id)["owner"] == ""


def test_reviewer_status_changes_clear_the_attempt_atomically(db):
    s, settings, _ = db
    j1, j2 = _approved(s, "", 2)
    a1, a2 = _claim(s, j1), _claim(s, j2)
    repo = JobRepository(s)
    # Core compare-and-set (feed Skip / Undo)
    assert repo.transition_status(j1.id, JobStatus.SKIPPED, frozenset({A})) is True
    s.commit()
    row = _row(settings, j1.id)
    assert row["status"] == JobStatus.SKIPPED and row["attempt"] is None
    assert row["owner"] == ""  # adopted owner handed back
    # ORM assignment (queue reject, bots, retry)
    repo.update_status(j2.id, JobStatus.REJECTED)
    s.commit()
    row = _row(settings, j2.id)
    assert row["attempt"] is None and row["owner"] == ""
    assert apply_state.finish(s, a1, success=True) is False
    assert apply_state.finish(s, a2, success=True) is False
    assert _row(settings, j1.id)["status"] == JobStatus.SKIPPED


def test_unrelated_edit_does_not_supersede_an_attempt(db):
    s, _, _ = db
    (j,) = _approved(s)
    a = _claim(s, j)
    JobRepository(s).toggle_bookmark(j.id)  # bumps updated_at
    s.commit()
    assert apply_state.heartbeat(s, a) is True
    assert apply_state.finish(s, a, success=False, error="x") is True


def test_migration_adds_attempt_columns_to_an_old_database(tmp_path):
    import sqlalchemy

    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'old.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    engine = sqlalchemy.create_engine(settings.database_url)
    with engine.begin() as conn:
        for col in (
            "apply_attempt_id",
            "apply_attempt_expires_at",
            "apply_attempt_adopted",
        ):
            conn.execute(sqlalchemy.text(f"ALTER TABLE jobs DROP COLUMN {col}"))
    engine.dispose()
    reset_engine()
    assert schema_needs_migration(settings) is True
    init_db(settings)
    assert schema_needs_migration(settings) is False
    init_db(settings)  # idempotent
    reset_engine()


# ---- per-finding regressions through the real pipeline ---------------------


def _setup_run(db, monkeypatch, **env):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    calls = _patch_apply_env(monkeypatch, **env)
    return s, settings, str(profiles / "alice.yaml"), calls


def _reviewer(settings, fn):
    other = get_session(settings)
    try:
        fn(other, JobRepository(other))
        other.commit()
    finally:
        other.close()


def test_skip_during_the_attempt_aborts_the_submit_and_is_never_overwritten(
    db, monkeypatch
):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_open=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert calls == []  # the pre-submit check aborted it
    row = _row(settings, s.query(Job).one().id)
    assert row["status"] == JobStatus.SKIPPED and row["attempt"] is None
    assert s.query(Application).count() == 0
    assert stats["skipped"] == 1


def test_result_is_not_written_over_a_reviewer_decision_made_during_submit(
    db, monkeypatch
):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.update_status(o.query(Job).one().id, JobStatus.MATCHED),
        ),
    )
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    assert calls == ["j1"]  # the click was already in progress (inherent window)
    row = _row(settings, s.query(Job).one().id)
    assert row["status"] == JobStatus.MATCHED  # the reviewer's decision, not APPLIED
    # the submit that already went out is still on record, with a note
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.SUBMITTED
    assert "before a reviewer decision" in app.error_message


def test_undo_and_reapprove_under_another_profile_supersedes_the_old_worker(
    db, monkeypatch
):
    def reapprove(o, r):
        job = o.query(Job).one()
        r.update_status(job.id, JobStatus.MATCHED)
        job.profile_name = "bob"
        job.status = A

    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_open=lambda posting: _reviewer(settings, reapprove),
    )
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    assert calls == []
    row = _row(settings, s.query(Job).one().id)
    assert row["status"] == A and row["owner"] == "bob" and row["attempt"] is None


def test_dry_run_normal_queue_never_writes(db, monkeypatch):
    from unittest.mock import MagicMock

    s, settings, _, calls = _setup_run(db, monkeypatch)
    settings.agent.dry_run = True
    _approved(s, "alice")
    jobs = s.query(Job).all()
    before = _row(settings, jobs[0].id)
    stats = {"applied": 0, "failed": 0, "skipped": 0}
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=s,
        app_repo=MagicMock(),
        ai_client=object(),
        resume_tailor=object(),
        cover_letter_gen=object(),
        candidate_summary="",
        profile={},
        stats=stats,
    )
    assert stats["applied"] == 1 and calls == []
    assert _row(settings, jobs[0].id) == before
    assert s.query(Application).count() == 0


def test_normal_queue_uses_the_same_claim_and_is_superseded_during_login(
    db, monkeypatch
):
    from unittest.mock import MagicMock

    s, settings, _, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice")
    jobs = s.query(Job).all()

    def reapprove(o, r):
        job = o.query(Job).one()
        r.update_status(job.id, JobStatus.MATCHED)
        job.profile_name = "bob"
        job.status = A

    monkeypatch.undo()
    _patch_apply_env(monkeypatch, on_login=lambda: _reviewer(settings, reapprove))
    stats = {"applied": 0, "failed": 0, "skipped": 0}
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=s,
        app_repo=MagicMock(),
        ai_client=object(),
        resume_tailor=object(),
        cover_letter_gen=object(),
        candidate_summary="",
        profile={},
        stats=stats,
    )
    assert stats["skipped"] == 1 and stats["applied"] == 0
    assert _row(settings, jobs[0].id)["owner"] == "bob"


def test_failure_with_an_unrelated_edit_is_still_recorded(db, monkeypatch):
    s, settings, path, _ = _setup_run(
        db,
        monkeypatch,
        apply_error=RuntimeError("boom"),
        on_apply=lambda posting: _reviewer(
            settings, lambda o, r: r.toggle_bookmark(o.query(Job).one().id)
        ),
    )
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert stats["failed"] == 1
    s.expire_all()
    job = s.query(Job).one()
    assert job.status == JobStatus.APPLY_FAILED and job.apply_attempt_id is None
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.FAILED and "boom" in app.error_message


def test_interrupt_before_submit_releases_an_adopted_owner(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_open=interrupt)
    _approved(s, "")
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    row = _row(settings, s.query(Job).one().id)
    assert row == {"status": A, "owner": "", "attempt": None, "adopted": False}
    assert calls == []


def test_crashed_worker_owner_is_freed_for_another_profile(db, monkeypatch):
    s, settings, tmp_path = db
    (j,) = _approved(s)
    assert _claim(s, j, "alice")  # worker "crashes": never finishes
    far = apply_state._now() + timedelta(hours=1)
    repo = JobRepository(s)
    # a different profile's selection sees the job as blank once the lease lapses
    from sqlalchemy import select

    visible = s.scalars(
        select(Job).where(Job.status == A, apply_state.claimable_by("bob", far))
    ).all()
    assert [x.id for x in visible] == [j.id]
    at = _claim(s, j, "bob", now=far)
    assert at and _row(settings, j.id)["owner"] == "bob"
    assert repo  # silence unused


def test_retry_is_immediately_claimable(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLY_FAILED))
    s.commit()
    job = s.query(Job).one()
    s.add(Application(job_id=job.id, status=ApplicationStatus.FAILED))
    s.commit()
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 200
    s.expire_all()
    job = s.query(Job).one()
    at = _claim(s, job, "alice")
    assert at is not None
    s.close()
    reset_engine()


# ---- the claim is not a held transaction ------------------------------------


def test_no_write_transaction_is_open_during_the_slow_steps(db, monkeypatch):
    done = {}

    def writer(stage):
        def write(posting=None):
            # A second connection must be able to write while the worker is busy.
            other = get_session(settings)
            try:
                JobRepository(other).toggle_bookmark(other.query(Job).one().id)
                other.commit()
                done[stage] = True
            finally:
                other.close()

        return write

    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_login=writer("login"),
        on_open=writer("open"),
        on_apply=writer("submit"),
    )
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert done == {"login": True, "open": True, "submit": True}
    assert calls == ["j1"] and stats["applied"] == 1 and stats["failed"] == 0
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.APPLIED


# ---- sequence / invariant test ----------------------------------------------


def test_random_interleavings_keep_the_invariants(db):
    from sqlalchemy import text

    s, settings, _ = db
    s.execute(text("PRAGMA synchronous=OFF"))  # speed only; the logic is unchanged
    s.commit()
    repo = JobRepository(s)
    rng = random.Random(7)
    claimable = {A, JobStatus.AUTO_APPROVED}

    def snapshot(job_id):
        s.expire_all()
        j = s.get(Job, job_id)
        app = s.query(Application).filter_by(job_id=job_id).first()
        return (
            j.status,
            j.profile_name,
            j.apply_attempt_id,
            j.apply_attempt_adopted,
            None if app is None else (app.status, app.error_message),
        )

    for seq in range(150):
        s.query(Application).delete()
        s.query(Job).delete()
        s.commit()
        s.add(_job(1, "", A))
        s.commit()
        job_id = s.query(Job).one().id
        clock = apply_state._now()
        attempts: list[apply_state.Attempt] = []
        for _ in range(25):
            action = rng.choice(
                [
                    "claim_a", "claim_b", "heartbeat", "finish_ok", "finish_fail",
                    "release", "skip", "undo_reapprove", "retry", "lapse", "bookmark",
                ]
            )  # fmt: skip
            before = snapshot(job_id)
            s.expire_all()
            job = s.get(Job, job_id)
            current_id = job.apply_attempt_id
            att = rng.choice(attempts) if attempts else None
            if action in ("claim_a", "claim_b"):
                live_before = (
                    current_id is not None
                    and job.apply_attempt_expires_at is not None
                    and job.apply_attempt_expires_at > clock
                )
                at = apply_state.claim(
                    s,
                    job_id,
                    expected_owner=apply_state.effective_owner(job, clock),
                    profile_id="alice" if action == "claim_a" else "bob",
                    now=clock,
                )
                if at:
                    assert not live_before, "two live attempts"
                    attempts.append(at)
            elif action == "heartbeat" and att:
                ok = apply_state.heartbeat(s, att, now=clock)
                assert ok == (att.attempt_id == current_id)
            elif action in ("finish_ok", "finish_fail") and att:
                expected = att.attempt_id == current_id and job.status in claimable
                ok = apply_state.finish(s, att, success=action == "finish_ok")
                assert ok == expected
                if not ok:
                    assert snapshot(job_id) == before, "superseded attempt wrote"
            elif action == "release" and att:
                ok = apply_state.release(s, att)
                assert ok == (att.attempt_id == current_id)
            elif action == "skip":
                repo.transition_status(job_id, JobStatus.SKIPPED, frozenset(claimable))
                s.commit()
            elif action == "undo_reapprove":
                j = s.get(Job, job_id)
                if j.status in (
                    JobStatus.SKIPPED,
                    JobStatus.MATCHED,
                    JobStatus.APPLIED,
                    JobStatus.APPLY_FAILED,
                ):
                    j.profile_name = rng.choice(["", "alice", "bob"])
                    j.status = A
                    s.commit()
            elif action == "retry":
                j = s.get(Job, job_id)
                if j.status == JobStatus.APPLY_FAILED:
                    j.status = A
                    s.commit()
            elif action == "lapse":
                clock = clock + timedelta(hours=1)
            elif action == "bookmark":
                repo.toggle_bookmark(job_id)
                s.commit()

            # invariants after every step
            status, owner, attempt_id, adopted, _app = snapshot(job_id)
            if attempt_id is not None:
                assert status in claimable, "attempt outlived the approval"
            if before[0] == JobStatus.SKIPPED and action in (
                "heartbeat", "finish_ok", "finish_fail", "release", "claim_a", "claim_b",
            ):  # fmt: skip
                assert status == JobStatus.SKIPPED, "reviewer decision overwritten"
            if attempt_id is None:
                assert not adopted


def test_dry_run_apply_approved_does_not_release_expired_attempts(db, monkeypatch):
    s, settings, path, _ = _setup_run(db, monkeypatch)
    (j,) = _approved(s)
    assert _claim(s, j, "bob")  # adopted by a crashed worker
    s.execute(
        Job.__table__.update().values(
            apply_attempt_expires_at=apply_state._now() - timedelta(hours=1)
        )
    )
    s.commit()
    settings.agent.dry_run = True
    pipeline.apply_approved(settings, path)
    row = _row(settings, j.id)
    assert row["attempt"] is not None and row["owner"] == "bob"  # untouched


def test_interrupt_after_the_submit_started_is_never_released(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt  # outcome of the click is unknown

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=interrupt)
    _approved(s, "alice")
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    s.expire_all()
    job = s.query(Job).one()
    assert job.status == JobStatus.APPLY_FAILED  # not claimable again
    app = s.query(Application).one()
    assert "interrupted during submission" in app.error_message


def test_a_successful_submit_is_not_recorded_as_failed_when_persisting_fails(
    db, monkeypatch
):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice")
    real = apply_state.finish
    seen = []

    def flaky(session, attempt, **kw):
        seen.append(kw["success"])
        if len(seen) == 1:
            raise RuntimeError("database is busy")
        return real(session, attempt, **kw)

    monkeypatch.setattr(apply_state, "finish", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    assert seen == [True, True]  # retried as a success, never as a failure
    assert calls == ["j1"]
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.APPLIED


def test_after_the_submit_check_the_job_is_not_reclaimable_for_hours(db):
    s, _, _ = db
    (j,) = _approved(s)
    at = _claim(s, j)
    assert apply_state.heartbeat(s, at, lease=apply_state.SUBMIT_LEASE)
    soon = apply_state._now() + timedelta(hours=2)
    assert _claim(s, j, "alice", now=soon) is None  # outcome still unknown
    much_later = apply_state._now() + timedelta(hours=7)
    assert _claim(s, j, "alice", now=much_later) is not None


def test_preparation_failure_leaves_the_job_unclaimed(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "")

    def broken(job):
        raise RuntimeError("match result unreadable")

    monkeypatch.setattr(pipeline, "get_matched_skills_for_job", broken)
    stats = pipeline.apply_approved(settings, path)
    assert calls == [] and stats["failed"] == 1 and stats["adopted"] == 0
    row = _row(settings, s.query(Job).one().id)
    assert row == {"status": A, "owner": "", "attempt": None, "adopted": False}


def test_preparation_failure_in_the_normal_queue_leaves_the_job_unclaimed(
    db, monkeypatch
):
    from unittest.mock import MagicMock

    s, settings, _, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice")
    jobs = s.query(Job).all()
    stats = {"applied": 0, "failed": 0, "skipped": 0, "notes": []}
    alerts = MagicMock()
    monkeypatch.setattr(
        pipeline,
        "get_matched_skills_for_job",
        lambda job: (_ for _ in ()).throw(RuntimeError("unreadable")),
    )
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=s,
        app_repo=MagicMock(),
        ai_client=object(),
        resume_tailor=object(),
        cover_letter_gen=object(),
        candidate_summary="",
        profile={},
        stats=stats,
        alerts=alerts,
    )
    assert calls == []
    assert stats["notes"] and "could not be prepared" in stats["notes"][0]
    alerts.add_job.assert_called_once()
    assert _row(settings, jobs[0].id)["attempt"] is None


def _all_writes_fail(monkeypatch):
    def broken(session, attempt, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(apply_state, "finish", broken)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )


def test_unrecorded_success_is_reported_as_submitted_not_failed(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "")
    _all_writes_fail(monkeypatch)
    stats = pipeline.apply_approved(settings, path)
    assert calls == ["j1"]
    assert stats["applied"] == 1 and stats["failed"] == 0
    assert stats["adopted"] == 1  # the owner stays with the held attempt
    row = _row(settings, s.query(Job).one().id)
    assert row["attempt"] is not None and row["owner"] == "alice"


def test_unrecorded_failure_is_counted_failed_and_keeps_the_adoption(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch, submitted=False)
    _approved(s, "")
    _all_writes_fail(monkeypatch)
    stats = pipeline.apply_approved(settings, path)
    assert stats["failed"] == 1 and stats["applied"] == 0 and stats["adopted"] == 1


def test_submission_failure_details_survive_a_transient_write_error(db, monkeypatch):
    s, settings, path, _ = _setup_run(
        db, monkeypatch, apply_error=RuntimeError("platform said no")
    )
    _approved(s, "alice")
    real = apply_state.finish
    seen = []

    def flaky(session, attempt, **kw):
        seen.append(dict(kw))
        if len(seen) == 1:
            raise RuntimeError("database is busy")
        return real(session, attempt, **kw)

    monkeypatch.setattr(apply_state, "finish", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    assert len(seen) == 2 and seen[0] == seen[1]  # the same outcome was retried
    s.expire_all()
    app = s.query(Application).one()
    assert "platform said no" in app.error_message
    assert app.resume_path.endswith("r.pdf")
    assert app.cover_letter_path.endswith("c.pdf")


def test_retry_hands_back_an_adopted_owner_even_when_status_is_unchanged(
    tmp_path, monkeypatch
):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "", JobStatus.APPROVED))
    s.commit()
    job = s.query(Job).one()
    s.add(Application(job_id=job.id, status=ApplicationStatus.FAILED))
    s.commit()
    assert apply_state.claim(s, job.id, expected_owner="", profile_id="alice")
    s.execute(  # the worker died: its lease has lapsed
        Job.__table__.update().values(
            apply_attempt_expires_at=apply_state._now() - timedelta(hours=1)
        )
    )
    s.commit()
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 200
    row = _row(settings, job.id)
    assert row == {"status": A, "owner": "", "attempt": None, "adopted": False}
    s.close()
    reset_engine()


def test_a_real_write_failure_leaves_a_usable_session_for_the_next_job(db, monkeypatch):
    from sqlalchemy import event

    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice", 2)
    failures = {"left": 3}  # every retry for the first job's result fails

    def flaky_insert(mapper, connection, target):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise RuntimeError("disk I/O error")

    event.listen(Application, "before_insert", flaky_insert)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    try:
        stats = pipeline.apply_approved(settings, path)
    finally:
        event.remove(Application, "before_insert", flaky_insert)
    assert calls == ["j2", "j1"] or calls == ["j1", "j2"]
    s.expire_all()
    rows = {j.external_id: j for j in s.query(Job)}
    done = [j for j in rows.values() if j.status == JobStatus.APPLIED]
    held = [j for j in rows.values() if j.status == A and j.apply_attempt_id]
    assert len(done) == 1 and len(held) == 1  # the other job is held, not lost
    assert stats["applied"] == 2  # both were submitted


def test_claim_database_error_leaves_a_usable_session(db, monkeypatch):
    s, settings, _ = db
    (j,) = _approved(s)
    real = s.execute
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk I/O error")
        return real(*a, **k)

    monkeypatch.setattr(s, "execute", boom)
    with pytest.raises(RuntimeError):
        apply_state.claim(s, j.id, expected_owner="", profile_id="alice")
    assert apply_state.claim(s, j.id, expected_owner="", profile_id="alice")


def test_draft_failure_after_a_recorded_submit_keeps_the_counters(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "")

    def broken(**kw):
        raise RuntimeError("draft model down")

    monkeypatch.setattr(pipeline, "generate_cold_email_draft", broken)
    stats = pipeline.apply_approved(settings, path)
    assert stats["applied"] == 1 and stats["failed"] == 0 and stats["adopted"] == 1
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.APPLIED


def test_generated_documents_are_scoped_to_the_attempt(db, monkeypatch):
    from tests.unit import test_profile_ids as helpers

    helpers.DOC_DIRS.clear()
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice", 2)
    pipeline.apply_approved(settings, path)
    dirs = [d for d in helpers.DOC_DIRS if d]
    attempts = {Path(d).parts[Path(d).parts.index("attempts") + 1] for d in dirs}
    assert len(attempts) == 2  # one private directory per attempt
    assert all(str(settings.data_dir) in d for d in dirs)


def test_interrupted_auto_apply_is_picked_up_not_stranded(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    s.add(_job(1, "alice", JobStatus.AUTO_APPROVED))  # stopped before claiming
    s.add(_job(2, "alice", JobStatus.AUTO_APPROVED))
    s.commit()
    j2 = s.query(Job).filter_by(external_id="j2").one()
    at = apply_state.claim(s, j2.id, expected_owner="alice", profile_id="alice")
    assert apply_state.release(s, at)  # stopped after claiming, before the submit
    assert _row(settings, j2.id)["status"] == JobStatus.AUTO_APPROVED
    stats = pipeline.apply_approved(settings, path)
    assert sorted(calls) == ["j1", "j2"] and stats["applied"] == 2


def test_failure_superseded_while_unrecorded_is_not_reported_as_a_failure(
    db, monkeypatch
):
    def skip_meanwhile(posting):
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )

    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        apply_error=RuntimeError("click failed"),
        on_apply=skip_meanwhile,
    )
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert stats["failed"] == 0 and stats["skipped"] == 1
    assert _row(settings, s.query(Job).one().id)["status"] == JobStatus.SKIPPED


def test_prep_failure_rolls_the_session_back_and_the_next_job_runs(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice", 2)
    real = pipeline.get_matched_skills_for_job
    seen = {"n": 0}
    rollbacks = {"n": 0}
    real_rollback = s.rollback

    def counting_rollback():
        rollbacks["n"] += 1
        return real_rollback()

    monkeypatch.setattr(s, "rollback", counting_rollback)
    monkeypatch.setattr(pipeline, "get_session", lambda settings: s)

    def flaky(job):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("read failed")
        return real(job)

    monkeypatch.setattr(pipeline, "get_matched_skills_for_job", flaky)
    stats = pipeline.apply_approved(settings, path)
    assert stats["failed"] == 1 and stats["applied"] == 1 and len(calls) == 1
    assert rollbacks["n"] >= 1


def test_draft_insert_failure_rolls_back_and_the_loop_continues(db, monkeypatch):
    from types import SimpleNamespace

    from job_agent.orchestrator import pipeline_steps

    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice", 2)

    class Broken:
        def __init__(self, session):
            self.session = session

        def exists_email_for_job(self, *a, **k):
            return False

        def create(self, **k):
            # the job already has an application row: a unique violation
            self.session.add(Application(job_id=k["related_job_id"]))
            self.session.flush()

    monkeypatch.setattr(pipeline_steps, "OutreachRepository", Broken)
    monkeypatch.setattr(
        pipeline_steps,
        "ColdEmailGenerator",
        lambda *a, **k: SimpleNamespace(generate=lambda **kw: {}),
    )
    monkeypatch.setattr(
        pipeline, "generate_cold_email_draft", pipeline_steps.generate_cold_email_draft
    )
    stats = pipeline.apply_approved(settings, path)
    assert stats["applied"] == 2 and stats["failed"] == 0
    s.expire_all()
    assert {j.status for j in s.query(Job)} == {JobStatus.APPLIED}


def test_unsaved_result_is_a_visible_warning(db, monkeypatch):
    from job_agent.dashboard.routes import actions

    s, settings, path, _ = _setup_run(db, monkeypatch)
    _approved(s, "")
    monkeypatch.setattr(
        apply_state, "finish", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    )
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    stats = pipeline.apply_approved(settings, path)
    assert stats["applied"] == 1 and stats["unsaved_results"] == 1
    html = actions._render_status(
        {
            "task_id": "t",
            "name": "Apply Approved",
            "status": "completed",
            "result": stats,
        }
    )
    assert "alert-warning" in html and "could not be saved" in html
    assert "unsaved_results" not in html


def test_count_claimable_by_platform(db):
    from job_agent.db.models import Platform

    s, _, _ = db
    s.add_all(
        [
            _job(1, "alice", A),
            _job(2, "alice", JobStatus.AUTO_APPROVED),
            _job(3, "bob", A),
            _job(4, "alice", JobStatus.MATCHED),
        ]
    )
    s.commit()
    got = JobRepository(s).count_claimable_by_platform([Platform.LINKEDIN], "alice")
    assert got == {Platform.LINKEDIN: 2}


def test_toast_undo_sends_token_and_owner_marker():
    from pathlib import Path

    js = (
        Path(__file__).parents[2] / "src/job_agent/dashboard/static/js/app.js"
    ).read_text()
    assert "token: undo.token" in js and "clear_owner: undo.clear_owner" in js


# ---- documents, dry-run decisions and the guarded fallback ------------------


def _job_with_pdf(settings, tmp_path, recorded_inside=True):
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLIED))
    s.commit()
    job = s.query(Job).one()
    outside = tmp_path / "elsewhere"
    outside.mkdir(exist_ok=True)
    pdf_dir = (
        settings.data_dir / "attempts" / "abc123" / "resumes"
        if recorded_inside
        else outside
    )
    pdf_dir.mkdir(parents=True, exist_ok=True)
    pdf = pdf_dir / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 attempt")
    s.add(
        Application(
            job_id=job.id, status=ApplicationStatus.SUBMITTED, resume_path=str(pdf)
        )
    )
    s.commit()
    jid = job.id
    s.close()
    return jid, pdf


def test_job_views_find_the_attempt_scoped_pdf(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # data_dir lives under HOME
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    jid, pdf = _job_with_pdf(settings, tmp_path)
    with app.test_client() as c:
        r = c.get(f"/jobs/{jid}/download-resume")
        assert r.status_code == 200 and r.data == b"%PDF-1.4 attempt"
        assert "Draft saved" not in c.get(f"/feed/{jid}/panel").data.decode()
    reset_engine()


def test_resume_download_never_serves_a_file_outside_the_data_dir(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # data_dir lives under HOME
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    jid, pdf = _job_with_pdf(settings, tmp_path, recorded_inside=False)
    with app.test_client() as c:
        assert c.get(f"/jobs/{jid}/download-resume").status_code == 404
    reset_engine()


def test_find_resume_pdf_falls_back_to_the_legacy_flat_file(tmp_path):
    from types import SimpleNamespace

    from job_agent.dashboard.documents import find_resume_pdf

    settings = SimpleNamespace(data_dir=tmp_path)
    job = SimpleNamespace(company="Co One", external_id="x1", application=None)
    assert find_resume_pdf(settings, job) is None
    flat = tmp_path / "resumes"
    flat.mkdir()
    (flat / "Co_One_x1.pdf").write_bytes(b"pdf")
    assert find_resume_pdf(settings, job) == flat / "Co_One_x1.pdf"
    # a recorded traversal path is ignored in favour of the flat file
    job.application = SimpleNamespace(resume_path="../../etc/passwd.pdf")
    assert find_resume_pdf(settings, job) == flat / "Co_One_x1.pdf"


def test_blank_auto_approved_job_is_not_claimable_by_selection(db):
    from sqlalchemy import select

    s, _, _ = db
    s.add_all(
        [
            _job(1, "", JobStatus.AUTO_APPROVED),  # e.g. left by an old dry run
            _job(2, "alice", JobStatus.AUTO_APPROVED),  # interrupted auto-apply
            _job(3, "", A),
        ]
    )
    s.commit()
    got = s.scalars(
        select(Job).where(
            Job.status.in_(apply_state.CLAIMABLE), apply_state.claimable_by("alice")
        )
    ).all()
    assert sorted(j.external_id for j in got) == ["j2", "j3"]


def test_dry_run_auto_apply_leaves_the_job_for_review(monkeypatch):
    from job_agent.db.models import JobStatus as JS
    from tests.unit.test_notification_wiring import _run_pipeline_with_decisions

    sent = _run_pipeline_with_decisions(
        monkeypatch, ["auto_apply"], True, dry_run=True, owner="p"
    )
    assert sent.apply_calls == []
    assert sent.jobs["e0"].status == JS.QUEUED  # never a claimable AUTO_APPROVED


def test_prep_failure_fallback_is_a_conditional_transition(monkeypatch):
    from tests.unit import test_notification_wiring as w

    holder = {}
    sent = w._run_pipeline_with_decisions(
        monkeypatch,
        ["auto_apply"],
        True,
        owner="p",
        repo_out=holder,
        skills_error=RuntimeError("unreadable"),
    )
    args = holder["repo"].transition_status.call_args.args
    # only the still-current AUTO_APPROVED decision may be queued
    assert args[1] == JobStatus.QUEUED
    assert args[2] == frozenset({JobStatus.AUTO_APPROVED})
    assert sent.apply_calls == []


def test_prep_failure_keeps_a_reviewers_change(monkeypatch):
    from tests.unit import test_notification_wiring as w

    holder = {}

    def reviewer_won(repo):
        repo.transition_status.return_value = False  # status changed meanwhile

    sent = w._run_pipeline_with_decisions(
        monkeypatch,
        ["auto_apply"],
        True,
        owner="p",
        repo_out=holder,
        skills_error=RuntimeError("unreadable"),
        repo_setup=reviewer_won,
    )
    assert sent.apply_calls == []
    assert sent.result["queued"] == 0  # not counted as queued


def test_normal_queue_recovers_a_lapsed_adopted_attempt_under_the_run_profile(
    db, monkeypatch
):
    from unittest.mock import MagicMock

    s, settings, _, calls = _setup_run(db, monkeypatch)
    (j,) = _approved(s)
    assert _claim(s, j, "alice")  # adopted by a worker that then died
    s.execute(
        Job.__table__.update().values(
            apply_attempt_expires_at=apply_state._now() - timedelta(hours=1)
        )
    )
    s.commit()
    jobs = s.query(Job).all()  # exact-owner selection finds it as alice's
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=s,
        app_repo=MagicMock(),
        ai_client=object(),
        resume_tailor=pipeline.ResumeTailor(),
        cover_letter_gen=pipeline.CoverLetterGenerator(),
        candidate_summary="",
        profile={},
        stats={"applied": 0, "failed": 0, "skipped": 0},
        profile_id="alice",
    )
    assert calls == ["j1"]
    row = _row(settings, j.id)
    assert row["status"] == JobStatus.APPLIED and row["owner"] == "alice"


def test_system_fallback_never_cancels_a_live_attempt(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    s.query(Job).update({Job.status: JobStatus.AUTO_APPROVED})
    s.commit()
    at = _claim(s, j, "alice")
    repo = JobRepository(s)
    assert (
        repo.transition_status(
            j.id,
            JobStatus.QUEUED,
            frozenset({JobStatus.AUTO_APPROVED}),
            require_no_attempt=True,
        )
        is False
    )
    s.rollback()
    row = _row(settings, j.id)
    assert row["status"] == JobStatus.AUTO_APPROVED and row["attempt"] == at.attempt_id
    # without a live attempt the fallback applies
    assert apply_state.release(s, at)
    assert repo.transition_status(
        j.id,
        JobStatus.QUEUED,
        frozenset({JobStatus.AUTO_APPROVED}),
        require_no_attempt=True,
    )


def test_job_slug_containing_challenge_is_not_an_auth_route():
    from job_agent.browser.auth import linkedin_url_is_app

    ok = "https://www.linkedin.com/jobs/view/engineer-at-challenge-manufacturing-4418421574"
    assert linkedin_url_is_app(ok)
    for blocked in (
        "https://www.linkedin.com/checkpoint/challenge/abc",
        "https://www.linkedin.com/login",
        "https://www.linkedin.com/uas/login?x=1",
        "https://www.linkedin.com/authwall?trk=x",
    ):
        assert not linkedin_url_is_app(blocked)


def test_cancelled_task_keeps_its_group_until_the_worker_exits():
    import threading

    from job_agent.dashboard.tasks import TaskRunner

    runner = TaskRunner()
    gate = threading.Event()
    a, ok1 = runner.run_exclusive("X (a)", gate.wait, exclusive_group="g")
    try:
        assert ok1 and runner.cancel(a)  # shown as cancelled, thread still alive
        b, ok2 = runner.run_exclusive("X (b)", lambda: None, exclusive_group="g")
        assert not ok2 and b == a
    finally:
        gate.set()
    import time

    for _ in range(100):  # the worker exits shortly after the gate opens
        c, ok3 = runner.run_exclusive("X (c)", lambda: None, exclusive_group="g")
        if ok3:
            break
        time.sleep(0.05)
    assert ok3


def test_failure_before_submit_is_superseded_when_the_reviewer_skipped(db, monkeypatch):
    def skip_then_break(posting):
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )
        raise RuntimeError("posting check failed")

    s, settings, path, calls = _setup_run(db, monkeypatch, on_open=skip_then_break)
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert calls == [] and stats["failed"] == 0 and stats["skipped"] == 1
    assert _row(settings, s.query(Job).one().id)["status"] == JobStatus.SKIPPED


def test_real_document_generators_take_the_attempt_output_dir():
    import inspect

    from job_agent.ai.cover_letter import CoverLetterGenerator
    from job_agent.ai.resume_tailor import ResumeTailor

    for fn in (ResumeTailor.tailor_and_save, CoverLetterGenerator.generate_and_save):
        assert "output_dir" in inspect.signature(fn).parameters


def test_profileless_drain_skips_owned_auto_approved_jobs(db, monkeypatch):
    s, settings, _ = db
    _patch_apply_env(monkeypatch)
    calls = _patch_apply_env(monkeypatch)
    s.add_all(
        [_job(1, "", A), _job(2, "alice", JobStatus.AUTO_APPROVED), _job(3, "alice", A)]
    )
    s.commit()
    stats = pipeline.apply_approved(settings)  # no profile loaded
    assert sorted(calls) == ["j1", "j3"]  # explicit approvals, as before
    assert stats["other_profiles"] == 1
    assert _row(settings, s.query(Job).filter_by(external_id="j2").one().id)[
        "status"
    ] == (JobStatus.AUTO_APPROVED)


def test_cli_apply_approved_reports_left_alone_auto_approvals(db, monkeypatch):
    from click.testing import CliRunner

    import job_agent.main as main_mod

    s, settings, _ = db
    _patch_apply_env(monkeypatch)
    s.add(_job(1, "alice", JobStatus.AUTO_APPROVED))
    s.commit()
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    res = CliRunner().invoke(main_mod.cli, ["apply-approved"])
    assert res.exit_code == 0, res.output
    assert "1 auto-approved job(s) belong to a profile" in res.output


def test_confirmed_submit_overtaken_by_a_skip_is_still_recorded(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert calls == ["j1"]
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED  # the reviewer's call
    app = s.query(Application).one()  # but the application is on record
    assert app.status == ApplicationStatus.SUBMITTED
    assert "before a reviewer decision" in app.error_message
    assert stats["applied"] == 1 and stats["late_submissions"] == 1


def test_late_submission_shows_in_the_dashboard_status():
    from job_agent.dashboard.routes import actions

    html = actions._render_status(
        {
            "task_id": "t",
            "name": "Apply Approved",
            "status": "completed",
            "result": {"applied": 1, "late_submissions": 1},
        }
    )
    assert "alert-warning" in html and "before your Skip/Undo took effect" in html
    assert "late_submissions" not in html


def test_save_resume_link_serves_the_just_saved_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    jid, recorded = _job_with_pdf(settings, tmp_path)
    flat = settings.data_dir / "resumes"
    flat.mkdir(parents=True, exist_ok=True)
    (flat / "Co1_j1.pdf").write_bytes(b"%PDF-1.4 preview")
    with app.test_client() as c:
        assert c.get(f"/jobs/{jid}/download-resume").data == b"%PDF-1.4 attempt"
        r = c.get(f"/jobs/{jid}/download-resume?source=preview")
        assert r.status_code == 200 and r.data == b"%PDF-1.4 preview"
    import inspect

    from job_agent.dashboard.routes import jobs

    assert "download-resume?source=preview" in inspect.getsource(jobs.save_resume)
    reset_engine()


def test_dry_run_pipeline_persists_no_auto_approved_job(db, monkeypatch):
    # Whatever happens inside a dry run, the stored status is never claimable.
    from job_agent.orchestrator import pipeline_steps

    s, settings, _ = db
    settings.agent.dry_run = True
    settings.matching.auto_apply_threshold = 80
    settings.matching.review_threshold = 50

    class Score:
        score = 90.0

    j = _job(1, "alice", JobStatus.MATCHED)
    s.add(j)
    s.commit()
    pipeline_steps.decide_job(j, Score(), settings)
    s.commit()
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.QUEUED


def test_late_submission_keeps_a_newer_attempts_evidence(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.SUBMITTED,
            resume_path="/b/resume.pdf",
            cover_letter_path="/b/cl.txt",
            error_message="",
        )
    )
    s.commit()
    apply_state.record_late_submission(
        s, at, resume_path="/a/resume.pdf", cover_letter_path="/a/cl.txt"
    )
    s.expire_all()
    app = s.query(Application).one()
    assert app.resume_path == "/b/resume.pdf" and app.cover_letter_path == "/b/cl.txt"
    assert "/a/resume.pdf" in app.error_message  # both attempts stay on record


def test_late_submission_does_not_keep_a_restored_adoption_in_the_stats(
    db, monkeypatch
):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "")  # blank: the worker adopts it
    stats = pipeline.apply_approved(settings, path)
    assert stats["late_submissions"] == 1 and stats["applied"] == 1
    assert stats["adopted"] == 0  # the reviewer's Skip handed the owner back


def test_draft_wrapper_rolls_the_session_back_when_the_helper_raises(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    monkeypatch.setattr(
        pipeline,
        "generate_cold_email_draft",
        lambda **k: (_ for _ in ()).throw(RuntimeError("flush failed")),
    )
    pipeline._draft_after_submit(job=object(), session=session)
    session.rollback.assert_called_once()


def test_late_submission_over_a_newer_failure_keeps_its_evidence(db):
    s, _, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.FAILED,
            resume_path="/b/resume.pdf",
            error_message="B failed: timeout",
        )
    )
    s.commit()
    apply_state.record_late_submission(s, at, resume_path="/a/resume.pdf")
    s.expire_all()
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.SUBMITTED  # A really submitted
    assert app.resume_path == "/a/resume.pdf"  # the submitting attempt's documents
    assert "B failed: timeout" in app.error_message  # B's diagnostic kept as a note
    assert "/b/resume.pdf" in app.error_message and app.applied_at is not None


def test_submissions_record_the_applied_time(db):
    s, _, _ = db
    j1, j2 = _approved(s, "alice", 2)
    a1 = _claim(s, j1, "alice")
    assert apply_state.finish(s, a1, success=True)
    a2 = _claim(s, j2, "alice")
    apply_state.record_late_submission(s, a2)
    s.expire_all()
    assert all(a.applied_at is not None for a in s.query(Application))


def test_applications_page_shows_the_late_submission_note(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.SKIPPED))
    s.commit()
    jid = s.query(Job).one().id
    s.add(
        Application(
            job_id=jid,
            status=ApplicationStatus.SUBMITTED,
            error_message=apply_state.LATE_NOTE,
        )
    )
    s.commit()
    s.close()
    with app.test_client() as c:
        html = c.get("/applications/").data.decode()
    assert "Submitted before a reviewer decision" in html
    reset_engine()


def test_held_count_includes_blank_owned_approvals(db):
    from job_agent.db.models import Platform

    s, _, _ = db
    s.add_all([_job(1, "", A), _job(2, "alice", A), _job(3, "bob", A)])
    s.commit()
    got = JobRepository(s).count_claimable_by_platform([Platform.LINKEDIN], "alice")
    assert got == {Platform.LINKEDIN: 2}


def test_profileless_hint_names_a_command_that_exists():
    import inspect

    src = inspect.getsource(pipeline.apply_approved)
    assert "--profile" not in src.split("hint=")[1].split(")")[0]
    assert "run --once -p" in src


def test_apply_to_job_requires_an_attempt_scoped_document_dir():
    import inspect

    from job_agent.orchestrator.pipeline_steps import apply_to_job

    param = inspect.signature(apply_to_job).parameters["document_dir"]
    assert param.default is inspect.Parameter.empty  # mandatory: no shared paths


def test_repair_handles_a_missing_location(db):
    from job_agent.orchestrator.pipeline_steps import repair_duplicated_text

    s, _, _ = db
    j = _job(1, "alice", JobStatus.MATCHED)
    j.title = "Engineer\nEngineer"
    j.location = None
    s.add(j)
    s.commit()
    assert repair_duplicated_text(s, apply=True)["repaired"] == 1


def test_confirmed_submission_cannot_be_claimed_again_and_shows_as_applied(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(Application(job_id=j.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    assert apply_state.release(s, at)  # job is APPROVED again (Undo after a Skip)
    s.refresh(j)
    assert _claim(s, j, "alice") is None  # never a second submit
    assert apply_state.reconcile_submitted(s, j.id) is True
    assert _row(settings, j.id)["status"] == JobStatus.APPLIED


def test_worker_reconciles_an_already_submitted_approval(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    (j,) = _approved(s, "alice")
    s.add(Application(job_id=j.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    stats = pipeline.apply_approved(settings, path)
    assert calls == [] and stats["skipped"] == 1
    assert _row(settings, j.id)["status"] == JobStatus.APPLIED


def test_a_later_failure_never_downgrades_a_submitted_application(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.SUBMITTED,
            resume_path="/a/r.pdf",
        )
    )
    s.commit()
    assert apply_state.finish(s, at, success=False, error="Job closed before applying")
    s.expire_all()
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.SUBMITTED and app.resume_path == "/a/r.pdf"
    assert _row(settings, j.id)["status"] == JobStatus.APPLIED


def test_applications_page_error_is_readable_without_hover(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLY_FAILED))
    s.commit()
    jid = s.query(Job).one().id
    long_error = "boom " * 60
    s.add(
        Application(
            job_id=jid, status=ApplicationStatus.FAILED, error_message=long_error
        )
    )
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        html = c.get("/applications/").data.decode()
        assert "<details>" in html and long_error.strip() in html  # expandable
        assert f'id="app-error-{app_id}"' in html
        r = _post_retry(c, settings, app_id).data.decode()
    assert f'id="app-error-{app_id}"' in r and "hx-swap-oob" in r  # row refreshed
    assert "Pending" in r
    reset_engine()


def test_late_submission_records_exactly_the_submitted_documents(db):
    s, _, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.FAILED,
            resume_path="/b/resume.pdf",
            cover_letter_path="/b/cl.txt",
            error_message="B failed",
        )
    )
    s.commit()
    # A's cover letter generation failed, so it submitted without one.
    apply_state.record_late_submission(
        s, at, resume_path="/a/resume.pdf", cover_letter_path=""
    )
    s.expire_all()
    app = s.query(Application).one()
    assert app.resume_path == "/a/resume.pdf" and app.cover_letter_path == ""
    assert "/b/cl.txt" in app.error_message  # kept only as a diagnostic


def test_late_submission_persistence_is_retried(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    real = apply_state.record_late_submission
    n = {"calls": 0}

    def flaky(*a, **k):
        n["calls"] += 1
        if n["calls"] == 1:
            raise RuntimeError("database is busy")
        return real(*a, **k)

    monkeypatch.setattr(apply_state, "record_late_submission", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    stats = pipeline.apply_approved(settings, path)
    assert n["calls"] == 2 and stats["late_submissions"] == 1
    s.expire_all()
    assert s.query(Application).one().status == ApplicationStatus.SUBMITTED


def test_a_successor_success_keeps_the_first_submissions_evidence(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    first = _claim(s, j, "alice")
    assert apply_state.release(s, first)  # a reviewer action cleared the lease
    apply_state.record_late_submission(
        s, first, resume_path="/a/r.pdf", cover_letter_path="/a/c.txt"
    )
    # a successor that already holds a lease finishes with success afterwards
    s.execute(
        Job.__table__.update().values(
            apply_attempt_id="succ",
            apply_attempt_expires_at=apply_state._now() + timedelta(hours=1),
        )
    )
    s.commit()
    succ = apply_state.Attempt(j.id, "succ", False)
    assert apply_state.finish(s, succ, success=True, resume_path="/b/r.pdf")
    s.expire_all()
    app = s.query(Application).one()
    assert app.resume_path == "/a/r.pdf"  # the first submission stays the record
    assert "later attempt also submitted" in app.error_message
    assert "/b/r.pdf" in app.error_message


def test_late_record_is_a_hold_that_outlives_the_lease(db):
    s, settings, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    assert apply_state.release(s, at)  # a reviewer action cleared the lease
    apply_state.record_late_submission(s, at, resume_path="/a/r.pdf")
    s.refresh(j)
    far = apply_state._now() + timedelta(days=2)
    assert _claim(s, j, "alice", now=far) is None  # no lease needed for the hold


def test_unconfirmed_submission_is_not_recorded_as_submitted(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch, confirmed=False)
    _approved(s, "alice")
    stats = pipeline.apply_approved(settings, path)
    assert calls == ["j1"] and stats["applied"] == 0 and stats["failed"] == 1
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.APPLY_FAILED
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.FAILED
    assert "not confirmed" in app.error_message


def test_linkedin_applicator_marks_unconfirmed_success():
    import inspect

    from job_agent.platforms.linkedin import applicator

    src = inspect.getsource(applicator)
    assert src.count("self.last_apply_confirmed = False") >= 2


def test_overlapping_retry_requests_cannot_clear_a_workers_lease(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLY_FAILED))
    s.commit()
    job = s.query(Job).one()
    s.add(
        Application(job_id=job.id, status=ApplicationStatus.FAILED, error_message="x")
    )
    s.commit()
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 200
        s.expire_all()
        at = _claim(s, s.query(Job).one(), "alice")  # a worker claims the retry
        assert at is not None
        # a slower, overlapping request that read the old failure
        r = _post_retry(c, settings, app_id)
        assert r.status_code in (400, 409)  # refused, never applied
    row = _row(settings, job.id)
    assert row["attempt"] == at.attempt_id  # the lease survived
    s.close()
    reset_engine()


def test_retry_refuses_a_job_with_a_live_attempt_and_rolls_back(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    job = s.query(Job).one()
    s.add(
        Application(job_id=job.id, status=ApplicationStatus.FAILED, error_message="x")
    )
    s.commit()
    app_id = s.query(Application).one().id
    at = _claim(s, job, "alice")
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 409
    s.expire_all()
    assert s.query(Application).one().status == ApplicationStatus.FAILED  # rolled back
    assert _row(settings, job.id)["attempt"] == at.attempt_id
    s.close()
    reset_engine()


def test_application_errors_wrap(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLY_FAILED))
    s.commit()
    s.add(
        Application(
            job_id=s.query(Job).one().id,
            status=ApplicationStatus.FAILED,
            error_message="x" * 300,
        )
    )
    s.commit()
    s.close()
    with app.test_client() as c:
        html = c.get("/applications/").data.decode()
    assert "overflow-wrap: anywhere" in html
    reset_engine()


def test_linkedin_driver_exposes_the_applicators_confirmation_state():
    from types import SimpleNamespace

    from job_agent.platforms.linkedin.driver import LinkedInDriver

    d = object.__new__(LinkedInDriver)
    d._applicator = SimpleNamespace(last_apply_confirmed=False)
    assert d.last_apply_confirmed is False
    d._applicator = None
    assert d.last_apply_confirmed is True  # nothing unconfirmed to report


def test_confirmation_flag_is_reset_for_every_application():
    import inspect

    from job_agent.platforms.linkedin import applicator

    src = inspect.getsource(applicator.LinkedInApplicator._do_apply)
    # reset before any early return, so a prior unconfirmed job cannot leak
    assert src.index("self.last_apply_confirmed = True") < src.index("return")


def _failed_app(tmp_path, monkeypatch, note=""):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLY_FAILED))
    s.commit()
    s.add(
        Application(
            job_id=s.query(Job).one().id,
            status=ApplicationStatus.FAILED,
            error_message=note,
        )
    )
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    return app, settings, app_id


def test_retry_of_an_unconfirmed_result_needs_explicit_confirmation(
    tmp_path, monkeypatch
):
    app, settings, app_id = _failed_app(
        tmp_path, monkeypatch, apply_state.UNCONFIRMED_NOTE
    )
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 400  # not confirmed
        assert _post_retry(c, settings, app_id, checked="1").status_code == 200
    s = get_session(settings)
    row = s.query(Application).one()
    assert row.status == ApplicationStatus.PENDING
    assert "not confirmed by the platform" in row.error_message  # kept in history
    s.close()
    reset_engine()


def test_retry_is_a_compare_and_set_on_the_revision_the_reviewer_saw(
    tmp_path, monkeypatch
):
    app, settings, app_id = _failed_app(tmp_path, monkeypatch, "old failure")
    with app.test_client() as c:
        stale = "2000-01-01T00:00:00"  # the page was loaded before a newer result
        r = c.post(f"/applications/retry/{app_id}", data={"rev": stale})
        assert r.status_code == 409
        assert c.post(f"/applications/retry/{app_id}").status_code == 400  # no rev
    s = get_session(settings)
    assert s.query(Application).one().status == ApplicationStatus.FAILED  # untouched
    s.close()
    reset_engine()


def test_feed_apply_refuses_an_unavailable_profile(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "", JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply", data={"profile": "ghost.yaml"})
        assert r.status_code == 400
    s = get_session(settings)
    j = s.get(Job, jid)
    assert j.status == JobStatus.QUEUED and j.profile_name == ""  # nothing persisted
    s.close()
    reset_engine()


def test_failed_adopted_attempt_keeps_the_owner_of_a_submitted_job(db):
    s, settings, _ = db
    (j,) = _approved(s, "")
    at = _claim(s, j, "alice")  # adopts
    s.add(Application(job_id=j.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    assert apply_state.finish(s, at, success=False, error="posting closed")
    row = _row(settings, j.id)
    assert row["status"] == JobStatus.APPLIED and row["owner"] == "alice"


def test_superseded_unconfirmed_result_keeps_its_note(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        confirmed=False,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED  # the reviewer's call
    app = s.query(Application).one()
    assert app.error_message == apply_state.UNCONFIRMED_NOTE


def test_errors_during_the_submit_step_require_a_checked_retry(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db, monkeypatch, apply_error=RuntimeError("confirmation timed out")
    )
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    s.expire_all()
    msg = s.query(Application).one().error_message
    assert msg.startswith(apply_state.UNCONFIRMED_NOTE) and "timed out" in msg


def test_interrupted_submit_requires_a_checked_retry(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=interrupt)
    _approved(s, "alice")
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    s.expire_all()
    msg = s.query(Application).one().error_message
    assert msg.startswith(apply_state.UNCONFIRMED_NOTE) and "interrupted" in msg


def test_failed_thread_start_releases_the_group_reservation(monkeypatch):
    import threading

    from job_agent.dashboard.tasks import TaskRunner

    runner = TaskRunner()
    real_start = threading.Thread.start

    def broken(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", broken)
    with pytest.raises(RuntimeError):
        runner.run_exclusive("X (a)", lambda: None, exclusive_group="g")
    monkeypatch.setattr(threading.Thread, "start", real_start)
    b, ok = runner.run_exclusive("X (b)", lambda: None, exclusive_group="g")
    assert ok  # the failed start no longer blocks the group


def test_superseded_unconfirmed_note_failure_is_not_silent(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        confirmed=False,
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    monkeypatch.setattr(
        apply_state,
        "record_unconfirmed_note",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is busy")),
    )
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    stats = pipeline.apply_approved(settings, path)
    assert stats["unsaved_results"] == 1  # reported, not swallowed as "superseded"


def test_superseded_submit_exception_keeps_an_unconfirmed_warning(db, monkeypatch):
    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        apply_error=RuntimeError("confirmation timed out"),
        on_apply=lambda posting: _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        ),
    )
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED
    assert s.query(Application).one().error_message == apply_state.UNCONFIRMED_NOTE


def test_unconfirmed_note_is_added_to_an_existing_pending_or_failed_row(db):
    s, _, _ = db
    j1, j2 = _approved(s, "alice", 2)
    a1, a2 = _claim(s, j1, "alice"), _claim(s, j2, "alice")
    s.add_all(
        [
            Application(
                job_id=j1.id, status=ApplicationStatus.PENDING, resume_path="/p.pdf"
            ),
            Application(
                job_id=j2.id,
                status=ApplicationStatus.FAILED,
                resume_path="/f.pdf",
                error_message="other failure",
            ),
        ]
    )
    s.commit()
    apply_state.record_unconfirmed_note(s, a1)
    apply_state.record_unconfirmed_note(s, a2)
    s.expire_all()
    rows = {a.job_id: a for a in s.query(Application)}
    assert rows[j1.id].status == ApplicationStatus.PENDING
    assert rows[j1.id].resume_path == "/p.pdf"  # status and documents kept
    assert rows[j1.id].error_message.startswith(apply_state.UNCONFIRMED_NOTE)
    assert rows[j2.id].error_message.startswith(apply_state.UNCONFIRMED_NOTE)
    assert "other failure" in rows[j2.id].error_message


def test_a_later_ordinary_failure_keeps_the_standing_warning(db):
    s, _, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")  # claimed before the warning row appears
    s.add(
        Application(
            job_id=j.id,
            status=ApplicationStatus.FAILED,
            error_message=apply_state.UNCONFIRMED_NOTE,
        )
    )
    s.commit()
    assert apply_state.finish(s, at, success=False, error="Job closed before applying")
    s.expire_all()
    msg = s.query(Application).one().error_message
    assert msg.startswith(apply_state.UNCONFIRMED_NOTE) and "Job closed" in msg


def test_a_submitted_row_is_left_unchanged_by_the_unconfirmed_note(db):
    s, _, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(job_id=j.id, status=ApplicationStatus.SUBMITTED, error_message="ok")
    )
    s.commit()
    apply_state.record_unconfirmed_note(s, at)
    s.expire_all()
    assert s.query(Application).one().error_message == "ok"


def test_approved_count_excludes_jobs_with_a_recorded_submission(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add_all([_job(1, "alice", A), _job(2, "alice", A)])
    s.commit()
    j2 = s.query(Job).filter_by(external_id="j2").one()
    s.add(Application(job_id=j2.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    s.close()
    with app.test_client() as c:
        assert "Apply approved (1)" in c.get("/feed/approved-action").data.decode()
    reset_engine()


def test_interrupted_and_superseded_submit_keeps_an_unconfirmed_warning(
    db, monkeypatch
):
    def skip_then_interrupt(posting):
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=skip_then_interrupt)
    _approved(s, "alice")
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED
    assert s.query(Application).one().error_message == apply_state.UNCONFIRMED_NOTE


def test_a_standing_unconfirmed_warning_blocks_claim_until_checked(
    tmp_path, monkeypatch
):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPROVED))  # re-approved after Undo of a Skip
    s.commit()
    job = s.query(Job).one()
    s.add(
        Application(
            job_id=job.id,
            status=ApplicationStatus.FAILED,
            error_message=apply_state.UNCONFIRMED_NOTE,
        )
    )
    s.commit()
    assert _claim(s, job, "alice") is None  # refused: unchecked uncertainty
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id).status_code == 400  # needs the check
        assert _post_retry(c, settings, app_id, checked="1").status_code == 200
    s.expire_all()
    assert _claim(s, s.query(Job).one(), "alice") is not None  # now eligible
    s.close()
    reset_engine()


def test_a_pending_warning_row_can_be_checked_and_retried(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    s.add(
        Application(
            job_id=s.query(Job).one().id,
            status=ApplicationStatus.PENDING,
            error_message=apply_state.UNCONFIRMED_NOTE,
        )
    )
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        assert _post_retry(c, settings, app_id, checked="1").status_code == 200
    reset_engine()


def test_dashboard_apply_approved_refuses_an_unavailable_profile(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    with app.test_client() as c:
        r = c.post("/actions/apply-approved", data={"profile": "ghost.yaml"})
        assert r.status_code == 400 and b"not available" in r.data
    reset_engine()


def test_approval_under_another_profile_is_refused_before_committing(
    tmp_path, monkeypatch
):
    import json

    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"})
        assert r.status_code == 409
        msg = json.loads(r.headers["HX-Trigger"])["toast"]["message"]
        assert "alice" in msg and "switch" in msg
        # the owner's own selection still approves it
        assert (
            c.post(f"/feed/{jid}/apply", data={"profile": "alice.yaml"}).status_code
            == 200
        )
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.APPROVED
    s.close()
    reset_engine()


def test_409_left_the_job_untouched(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        assert (
            c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"}).status_code
            == 409
        )
    s = get_session(settings)
    row = s.get(Job, jid)
    assert row.status == JobStatus.QUEUED and row.profile_name == "alice"
    s.close()
    reset_engine()


def test_submitted_row_can_be_reopened_after_a_platform_check(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLIED))
    s.commit()
    job = s.query(Job).one()
    s.add(Application(job_id=job.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        # without the explicit check or reopen flag a submitted row is refused
        assert _post_retry(c, settings, app_id).status_code == 400
        assert _post_retry(c, settings, app_id, reopen="1").status_code == 400
        assert (
            _post_retry(c, settings, app_id, reopen="1", checked="1").status_code == 200
        )
    s.expire_all()
    assert s.query(Application).one().status == ApplicationStatus.PENDING
    assert "Reopened after checking" in s.query(Application).one().error_message
    assert s.query(Job).one().status == JobStatus.APPROVED
    assert _claim(s, s.query(Job).one(), "alice") is not None
    s.close()
    reset_engine()


def test_profileless_count_only_counts_explicit_approvals(tmp_path, monkeypatch):
    from job_agent.dashboard.routes.feed import approved_apply_count

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add_all([_job(1, "alice", A), _job(2, "alice", JobStatus.AUTO_APPROVED)])
    s.commit()
    assert approved_apply_count(s, "") == 1  # the CLI drain skips auto-approved
    assert approved_apply_count(s, "alice") == 2
    s.close()
    reset_engine()


def test_unconfirmed_note_write_never_touches_a_late_submission(db):
    s, _, _ = db
    (j,) = _approved(s, "alice")
    at = _claim(s, j, "alice")
    s.add(
        Application(
            job_id=j.id, status=ApplicationStatus.SUBMITTED, error_message="late note"
        )
    )
    s.commit()
    apply_state.record_unconfirmed_note(s, at)  # a stale write must not apply
    s.expire_all()
    assert s.query(Application).one().error_message == "late note"


def test_interrupted_submit_keeps_the_document_paths(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=interrupt)
    _approved(s, "alice")
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    s.expire_all()
    app = s.query(Application).one()
    assert app.resume_path.endswith("r.pdf") and app.cover_letter_path.endswith("c.pdf")


def test_a_failed_warning_write_does_not_replace_the_interrupt(db, monkeypatch):
    def skip_then_interrupt(posting):
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=skip_then_interrupt)
    _approved(s, "alice")
    monkeypatch.setattr(
        apply_state,
        "record_unconfirmed_note",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is busy")),
    )
    with pytest.raises(KeyboardInterrupt):  # not the database error
        pipeline.apply_approved(settings, path)


def test_count_excludes_jobs_a_worker_is_submitting_even_without_a_profile(
    tmp_path, monkeypatch
):
    from job_agent.dashboard.routes.feed import approved_apply_count

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add_all([_job(1, "alice", A), _job(2, "alice", A)])
    s.commit()
    j2 = s.query(Job).filter_by(external_id="j2").one()
    assert _claim(s, j2, "alice")
    assert approved_apply_count(s, "") == 1
    s.close()
    reset_engine()


def test_windows_uri_drive_paths_are_normalised():
    from job_agent.db.session import _native_uri_path

    assert _native_uri_path("/C:/data/jobs.db", windows=True) == "C:/data/jobs.db"
    assert _native_uri_path("/C:/data/jobs.db", windows=False) == "/C:/data/jobs.db"
    assert _native_uri_path("/tmp/jobs.db", windows=True) == "/tmp/jobs.db"


def test_blank_owner_claim_loses_to_a_profile_that_got_there_first(db):
    s, settings, _ = db
    s.add(_job(1, "", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()  # this run read the job while it was unowned
    other = get_session(settings)
    other.query(Job).update({Job.profile_name: "alice"})
    other.commit()
    other.close()
    pipeline._claim_blank_owner(job, "bob", session=s)
    s.commit()
    s.expire_all()
    assert s.query(Job).one().profile_name == "alice"  # first claim stands


def test_blank_owner_claim_assigns_when_still_unowned(db):
    s, _, _ = db
    s.add(_job(1, "", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()
    pipeline._claim_blank_owner(job, "bob", session=s)
    s.commit()
    s.expire_all()
    assert s.query(Job).one().profile_name == "bob"


def test_heartbeat_rechecks_the_submission_holds(db):
    s, settings, _ = db
    j1, j2 = _approved(s, "alice", 2)
    a1, a2 = _claim(s, j1, "alice"), _claim(s, j2, "alice")
    # a confirmation / warning recorded after the claim, before the click
    s.add(Application(job_id=j1.id, status=ApplicationStatus.SUBMITTED))
    s.add(
        Application(
            job_id=j2.id,
            status=ApplicationStatus.FAILED,
            error_message=apply_state.UNCONFIRMED_NOTE,
        )
    )
    s.commit()
    assert apply_state.heartbeat(s, a1) is False
    assert apply_state.heartbeat(s, a2) is False


def test_a_hold_found_at_the_heartbeat_aborts_the_submit_and_frees_the_attempt(
    db, monkeypatch
):
    def record_submission(posting):
        other = get_session(settings)
        try:
            other.add(
                Application(
                    job_id=other.query(Job).one().id,
                    status=ApplicationStatus.SUBMITTED,
                )
            )
            other.commit()
        finally:
            other.close()

    s, settings, path, calls = _setup_run(db, monkeypatch, on_open=record_submission)
    _approved(s, "alice")
    pipeline.apply_approved(settings, path)
    assert calls == []  # the click never happened
    assert _row(settings, s.query(Job).one().id)["attempt"] is None


def test_losing_the_blank_owner_claim_skips_the_job(db):
    s, settings, _ = db
    s.add(_job(1, "", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()
    other = get_session(settings)
    other.query(Job).update({Job.profile_name: "alice"})
    other.commit()
    other.close()
    assert pipeline._claim_blank_owner(job, "bob", session=s) is False
    s.rollback()
    assert pipeline._claim_blank_owner(_job(2, "", JobStatus.DISCOVERED), "bob") is True


def test_count_excludes_jobs_with_an_unchecked_warning(tmp_path, monkeypatch):
    from job_agent.dashboard.routes.feed import approved_apply_count

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add_all([_job(1, "alice", A), _job(2, "alice", A)])
    s.commit()
    j2 = s.query(Job).filter_by(external_id="j2").one()
    s.add(
        Application(
            job_id=j2.id,
            status=ApplicationStatus.FAILED,
            error_message=apply_state.UNCONFIRMED_NOTE,
        )
    )
    s.commit()
    assert approved_apply_count(s, "alice") == 1
    s.close()
    reset_engine()


def test_mark_applied_after_a_reopen_records_the_submission(tmp_path, monkeypatch):
    from job_agent.dashboard.routes.feed import _record_manual_application

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    job = s.query(Job).one()
    s.add(
        Application(
            job_id=job.id,
            status=ApplicationStatus.PENDING,
            error_message="Reopened after checking the platform; earlier: x",
        )
    )
    s.commit()
    _record_manual_application(s, job)
    s.commit()
    s.expire_all()
    row = s.query(Application).one()
    assert row.status == ApplicationStatus.SUBMITTED and row.applied_at is not None
    s.close()
    reset_engine()


def test_retry_sources_leave_other_profiles_rows_alone(db):
    from types import SimpleNamespace

    from job_agent.db.models import Platform

    s, _, _ = db
    s.add_all(
        [
            _job(1, "bob", JobStatus.DISCOVERED),  # someone else's
            _job(2, "", JobStatus.DISCOVERED),  # unowned: stays eligible
            _job(3, "alice", JobStatus.DISCOVERED),  # ours
        ]
    )
    s.commit()
    for j in s.query(Job):
        j.url = f"https://x/{j.external_id}"
    s.commit()
    driver = SimpleNamespace(platform=Platform.LINKEDIN, search_jobs=lambda *a, **k: [])
    got = pipeline._discover_postings(
        driver,
        {"keywords": [], "locations": [""]},
        JobRepository(s),
        platform=Platform.LINKEDIN,
        db_retry_limit=10,
        profile_id="alice",
    )
    ids = sorted(p.external_id for p, _ in got)
    assert ids == ["j2", "j3"]
    assert pipeline._owned_by_other(SimpleNamespace(profile_name="bob"), "alice")
    assert not pipeline._owned_by_other(SimpleNamespace(profile_name=""), "alice")


def test_an_error_path_that_misses_the_inner_handler_still_warns(db, monkeypatch):
    from sqlalchemy.orm import Session

    armed = {"on": False, "fired": False}
    real_rollback = Session.rollback

    def flaky_rollback(self):
        if armed["on"] and not armed["fired"]:
            armed["fired"] = True
            raise RuntimeError("rollback failed")
        return real_rollback(self)

    def fail_after_accepting(posting):
        armed["on"] = True

    s, settings, path, calls = _setup_run(
        db,
        monkeypatch,
        apply_error=RuntimeError("platform error after click"),
        on_apply=fail_after_accepting,
    )
    _approved(s, "alice")
    monkeypatch.setattr(Session, "rollback", flaky_rollback)
    pipeline.apply_approved(settings, path)
    monkeypatch.setattr(Session, "rollback", real_rollback)
    s.expire_all()
    msg = s.query(Application).one().error_message
    assert msg.startswith(apply_state.UNCONFIRMED_NOTE)


def test_uppercase_file_prefix_is_a_literal_filename():
    from sqlalchemy.engine import make_url

    from job_agent.db.session import _sqlite_file_path

    url = make_url("sqlite:///FILE:present.db?uri=true")
    assert _sqlite_file_path(url).as_posix() == "FILE:present.db"
    lower = make_url("sqlite:///file:/tmp/p.db?uri=true")
    assert _sqlite_file_path(lower).as_posix() == "/tmp/p.db"


def test_docs_describe_the_heartbeat_check_point_and_its_limit():
    from pathlib import Path

    text = (Path(__file__).parents[2] / "docs/apply-state-machine.md").read_text()
    assert "immediately before `driver.apply`" in text
    assert "does not stop it" in text


def test_undo_of_mark_applied_restores_a_promoted_pending_application(
    tmp_path, monkeypatch
):
    import json

    from job_agent.db.models import Platform

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    j = _job(1, "alice", JobStatus.QUEUED, plat=Platform.GREENHOUSE)
    s.add(j)
    s.commit()
    jid = s.query(Job).one().id
    s.add(
        Application(
            job_id=jid,
            status=ApplicationStatus.PENDING,
            error_message="Reopened after checking the platform; earlier: x",
        )
    )
    s.commit()
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/mark-applied")
        undo = json.loads(r.headers["HX-Trigger"])["toast"]["undo"]
        assert (
            c.post(
                undo["url"], data={k: undo[k] for k in ("status", "from", "token")}
            ).status_code
            == 200
        )
    s = get_session(settings)
    row = s.query(Application).one()
    assert row.status == ApplicationStatus.PENDING and row.applied_at is None
    assert row.error_message.startswith("Reopened after checking")  # history kept
    s.close()
    reset_engine()


def test_the_superseded_fallback_route_keeps_the_unconfirmed_warning(db, monkeypatch):
    from sqlalchemy.orm import Session

    armed = {"on": False, "fired": False}
    real_rollback = Session.rollback

    def flaky_rollback(self):
        if armed["on"] and not armed["fired"]:
            armed["fired"] = True
            raise RuntimeError("rollback failed")
        return real_rollback(self)

    def skip_then_fail(posting):
        armed["on"] = True
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )

    s, settings, path, calls = _setup_run(
        db, monkeypatch, apply_error=RuntimeError("boom"), on_apply=skip_then_fail
    )
    _approved(s, "alice")
    monkeypatch.setattr(Session, "rollback", flaky_rollback)
    pipeline.apply_approved(settings, path)
    monkeypatch.setattr(Session, "rollback", real_rollback)
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED
    assert s.query(Application).one().error_message == apply_state.UNCONFIRMED_NOTE


def test_interrupt_survives_a_failing_cleanup_write(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=interrupt)
    _approved(s, "alice")
    monkeypatch.setattr(
        apply_state,
        "finish",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is busy")),
    )
    with pytest.raises(KeyboardInterrupt):  # not the database error
        pipeline.apply_approved(settings, path)


def test_profile_ids_are_compared_exactly_not_trimmed():
    from types import SimpleNamespace

    assert not pipeline._owned_by_other(
        SimpleNamespace(profile_name="alice "), "alice "
    )
    assert pipeline._owned_by_other(SimpleNamespace(profile_name="alice "), "alice")
    assert not pipeline._owned_by_other(SimpleNamespace(profile_name="  "), "alice")


def test_strict_selection_never_substitutes_a_default(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import feed as feed_routes

    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    with pytest.raises(feed_routes.ProfileUnavailable):
        feed_routes.selected_profile_id(settings, "ghost.yaml", strict=True)
    # read-only views keep the default fallback
    assert feed_routes.selected_profile_id(settings, "ghost.yaml") == "alice"
    assert feed_routes.selected_profile_id(settings, "bob.yaml", strict=True) == "bob"
    reset_engine()


def test_feed_resolves_the_profile_once_even_if_the_listing_changes(
    tmp_path, monkeypatch
):
    from job_agent.dashboard.routes import feed as feed_routes

    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "", JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    real = feed_routes._get_profiles
    calls = {"n": 0}

    def shrinking():
        calls["n"] += 1
        return real() if calls["n"] == 1 else ["alice.yaml"]  # bob vanishes later

    monkeypatch.setattr(feed_routes, "_get_profiles", shrinking)
    with app.test_client() as c:
        assert (
            c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"}).status_code
            == 200
        )
    s = get_session(settings)
    assert s.get(Job, jid).profile_name == "bob"  # never the default "alice"
    s.close()
    reset_engine()


def test_apply_approved_runs_the_exact_requested_profile(tmp_path, monkeypatch):
    from unittest.mock import patch

    app, settings, profiles = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    with (
        app.test_client() as c,
        patch("job_agent.dashboard.routes.actions.task_runner") as runner,
    ):
        runner.run_exclusive.return_value = ("t1", True)
        c.post("/actions/apply-approved", data={"profile": "bob.yaml"})
        assert runner.run_exclusive.call_args.args[3].endswith("bob.yaml")
    reset_engine()


def test_reopen_cannot_override_a_newer_skip(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.SKIPPED))  # the reviewer skipped it since
    s.commit()
    job = s.query(Job).one()
    s.add(Application(job_id=job.id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    app_id = s.query(Application).one().id
    with app.test_client() as c:
        r = _post_retry(c, settings, app_id, reopen="1", checked="1")
        assert r.status_code == 409 and b"skipped" in r.data
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED  # the Skip stands
    assert s.query(Application).one().status == ApplicationStatus.SUBMITTED
    s.close()
    reset_engine()


def test_flat_preview_fallback_never_leaves_the_data_dir(tmp_path):
    from types import SimpleNamespace

    from job_agent.dashboard.documents import find_resume_pdf

    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "x.pdf").write_bytes(b"secret")
    data = tmp_path / "data"
    (data / "resumes").mkdir(parents=True)
    settings = SimpleNamespace(data_dir=data)
    # a company name that makes the flat path absolute
    job = SimpleNamespace(
        company=str(outside / "x")[:-1], external_id="", application=None
    )
    job.company = str(outside / "x")
    job.external_id = ""
    assert find_resume_pdf(settings, job) is None
    # a symlink at a normal flat name that points outside is refused too
    (data / "resumes" / "Co_1.pdf").symlink_to(outside / "x.pdf")
    link_job = SimpleNamespace(company="Co", external_id="1", application=None)
    assert find_resume_pdf(settings, link_job) is None


def test_run_pipeline_and_search_only_refuse_an_unavailable_profile(
    tmp_path, monkeypatch
):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    with app.test_client() as c:
        for url in ("/actions/run-pipeline", "/actions/discover-only"):
            r = c.post(url, data={"profile": "ghost.yaml"})
            assert r.status_code == 400 and b"not available" in r.data
    reset_engine()


def test_blank_profile_still_means_the_default_for_run_pipeline(tmp_path, monkeypatch):
    from unittest.mock import patch

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    with (
        app.test_client() as c,
        patch("job_agent.dashboard.routes.actions.task_runner") as runner,
        patch("job_agent.orchestrator.engine.OrchestratorEngine"),
    ):
        runner.run.return_value = "tid"
        c.post("/actions/run-pipeline", data={"profile": ""})
        assert runner.run.call_args.args[2].endswith("alice.yaml")
    reset_engine()


def test_retry_cannot_reverse_a_skip(tmp_path, monkeypatch):
    app, settings, app_id = _failed_app(tmp_path, monkeypatch, "old failure")
    s = get_session(settings)
    s.query(Job).update({Job.status: JobStatus.SKIPPED})
    s.commit()
    s.close()
    with app.test_client() as c:
        r = _post_retry(c, settings, app_id)
        assert r.status_code == 409 and b"skipped" in r.data and b"undo" in r.data
    s = get_session(settings)
    assert s.query(Job).one().status == JobStatus.SKIPPED
    assert s.query(Application).one().status == ApplicationStatus.FAILED  # rolled back
    s.close()
    reset_engine()


def test_checked_reopen_is_allowed_for_a_queued_job(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.QUEUED))  # where Undo put it back
    s.commit()
    s.add(Application(job_id=s.query(Job).one().id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        r = _post_retry(c, settings, app_id, reopen="1", checked="1")
        assert r.status_code == 200
    reset_engine()


def test_reopened_api_source_job_goes_back_to_the_manual_queue(tmp_path, monkeypatch):
    from job_agent.db.models import Platform

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLIED, plat=Platform.GREENHOUSE))
    s.commit()
    s.add(Application(job_id=s.query(Job).one().id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        assert (
            _post_retry(c, settings, app_id, reopen="1", checked="1").status_code == 200
        )
    s = get_session(settings)
    assert s.query(Job).one().status == JobStatus.QUEUED  # not APPROVED
    assert s.query(Application).one().error_message == (
        "Reopened after checking the platform"  # no "earlier: None"
    )
    s.close()
    reset_engine()


def test_profile_filenames_are_matched_exactly_not_trimmed(tmp_path, monkeypatch):
    from job_agent.dashboard.routes.actions import _strict_profile_path

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    path, refused = _strict_profile_path("alice.yaml", settings)
    assert refused is None and path.endswith("alice.yaml")
    path, refused = _strict_profile_path(" alice.yaml", settings)  # not the same file
    assert refused is not None and refused[1] == 400
    path, refused = _strict_profile_path("   ", settings)  # blank means the default
    assert refused is None and path.endswith("alice.yaml")
    reset_engine()


# ---- escaping, exact filenames, locks and the legacy-schema preview ----------


def test_reopen_response_escapes_the_job_title(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    j = _job(1, "alice", JobStatus.APPLY_FAILED)
    j.title = "<script>alert(1)</script>"
    s.add(j)
    s.commit()
    s.add(
        Application(
            job_id=s.query(Job).one().id,
            status=ApplicationStatus.FAILED,
            error_message="x",
        )
    )
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        html = _post_retry(c, settings, app_id).data.decode()
    assert "<script>" not in html and "&lt;script&gt;" in html
    reset_engine()


def test_resume_error_responses_escape_the_message(tmp_path, monkeypatch):
    from unittest.mock import patch

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.MATCHED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with (
        app.test_client() as c,
        patch(
            "job_agent.ai.client.AIClient", side_effect=RuntimeError("<img onerror=x>")
        ),
    ):
        r = c.post(f"/jobs/{jid}/save-resume", data={"resume_md": "# hi"})
    assert r.status_code == 500
    assert b"<img onerror" not in r.data and b"&lt;img" in r.data
    reset_engine()


def test_api_source_reopen_gives_manual_queue_instructions(tmp_path, monkeypatch):
    from job_agent.db.models import Platform

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.APPLIED, plat=Platform.GREENHOUSE))
    s.commit()
    s.add(Application(job_id=s.query(Job).one().id, status=ApplicationStatus.SUBMITTED))
    s.commit()
    app_id = s.query(Application).one().id
    s.close()
    with app.test_client() as c:
        html = _post_retry(c, settings, app_id, reopen="1", checked="1").data.decode()
    assert "manual queue" in html and "Apply Approved" not in html
    reset_engine()


def test_feed_selection_uses_the_exact_profile_filename(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import feed as feed_routes

    app, settings, profiles = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    (profiles / " alice.yaml").write_text("name: padded\n")
    assert (
        feed_routes.selected_profile_id(settings, " alice.yaml", strict=True)
        == " alice"
    )
    assert (
        feed_routes.selected_profile_id(settings, "alice.yaml", strict=True) == "alice"
    )
    with pytest.raises(feed_routes.ProfileUnavailable):
        feed_routes.selected_profile_id(settings, "alice.yaml ", strict=True)
    reset_engine()


def test_approval_checks_the_owner_inside_its_transaction(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "", JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    from job_agent.dashboard.routes import feed as feed_routes

    real = feed_routes.JobRepository.transition_status

    def alice_gets_it_first(self, *a, **k):
        other = get_session(settings)  # after the page read the job as unowned
        other.query(Job).update({Job.profile_name: "alice"})
        other.commit()
        other.close()
        return real(self, *a, **k)

    monkeypatch.setattr(
        feed_routes.JobRepository, "transition_status", alice_gets_it_first
    )
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"})
        assert r.status_code == 409
    s = get_session(settings)
    row = s.get(Job, jid)
    assert (
        row.status == JobStatus.QUEUED and row.profile_name == "alice"
    )  # not approved
    s.close()
    reset_engine()


def test_late_submission_takes_the_write_lock_before_reading(db):
    import inspect

    src = inspect.getsource(apply_state.record_late_submission)
    assert src.index("update(Job)") < src.index("select(Application)")


def test_migrate_dry_run_previews_a_database_without_the_new_columns(
    tmp_path, monkeypatch
):
    import sqlalchemy
    from click.testing import CliRunner

    import job_agent.main as main_mod

    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'legacy.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    s.add(_job(1, "Williams Dev", JobStatus.APPROVED))
    s.commit()
    s.close()
    reset_engine()
    engine = sqlalchemy.create_engine(settings.database_url)
    with engine.begin() as conn:
        for col in (
            "apply_attempt_id",
            "apply_attempt_expires_at",
            "apply_attempt_adopted",
        ):
            conn.execute(sqlalchemy.text(f"ALTER TABLE jobs DROP COLUMN {col}"))
    engine.dispose()
    profiles = _profiles(tmp_path / "pr", williams="name: Williams Dev\n")
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    res = CliRunner().invoke(
        main_mod.cli,
        ["migrate-profile-names", "--profiles-dir", str(profiles), "--dry-run"],
    )
    assert res.exit_code == 0, res.output
    assert "Would map 1 job(s)" in res.output and "without --dry-run" not in res.output
    # nothing was written: the old schema is exactly as it was
    engine = sqlalchemy.create_engine(settings.database_url)
    cols = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("jobs")}
    assert "apply_attempt_id" not in cols
    with engine.connect() as conn:
        owner = conn.execute(sqlalchemy.text("SELECT profile_name FROM jobs")).scalar()
    assert owner == "Williams Dev"
    engine.dispose()
    reset_engine()


def test_a_whitespace_owner_counts_as_blank_for_the_claim(db):
    s, _, _ = db
    s.add(_job(1, " \t\n ", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()
    assert pipeline._claim_blank_owner(job, "bob", session=s) is True
    s.commit()
    s.expire_all()
    assert s.query(Job).one().profile_name == "bob"


def test_all_countries_except_is_global_eligibility_not_a_place():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("All countries except US", remote_board=True) == (True, [])
    assert classify_remote("Luxor, Egypt", remote_board=True)[0] is False


def test_claiming_an_unowned_retry_does_not_hold_the_write_lock(db):
    s, settings, _ = db
    s.add_all([_job(1, "", JobStatus.DISCOVERED), _job(2, "alice", JobStatus.MATCHED)])
    s.commit()
    job = s.query(Job).filter_by(external_id="j1").one()
    assert pipeline._claim_blank_owner(job, "bob", session=s) is True
    other = get_session(settings)  # a dashboard action while matching would run
    try:
        other.execute(
            Job.__table__.update()
            .where(Job.__table__.c.external_id == "j2")
            .values(bookmarked=True)
        )
        other.commit()  # would block (lock timeout) if the claim still held it
    finally:
        other.close()


def test_whitespace_owner_is_blank_in_selection_counts_and_claims(db):
    from sqlalchemy import select

    s, settings, _ = db
    s.add_all(
        [
            _job(1, " \t\n ", A),  # a legacy whitespace owner
            _job(2, "bob", A),
            _job(3, "alice ", A),  # a nonblank id is exact, never trimmed
        ]
    )
    s.commit()
    got = s.scalars(
        select(Job).where(Job.status == A, apply_state.claimable_by("alice"))
    ).all()
    assert [j.external_id for j in got] == ["j1"]  # not bob's, not "alice "
    j1 = s.query(Job).filter_by(external_id="j1").one()
    assert apply_state.effective_owner(j1) == ""
    assert _claim(s, j1, "alice") is not None  # adopted like any blank owner
    assert JobRepository(s).count_approved_owned_by_others("alice") == 2
    assert apply_state.is_blank("\t\n ") and not apply_state.is_blank("alice ")


def test_a_skip_during_matching_is_never_overwritten(db):
    from types import SimpleNamespace

    from job_agent.orchestrator.pipeline_steps import match_job

    s, settings, _ = db
    s.add(_job(1, "alice", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()

    class Matcher:
        def match(self, posting, profile):
            # the reviewer skips the job while the AI request runs
            other = get_session(settings)
            other.query(Job).update({Job.status: JobStatus.SKIPPED})
            other.commit()
            other.close()
            return SimpleNamespace(score=0.9, error=False, prefiltered=False)

        def content_hash(self, posting, profile):
            return "h"

    stored = []
    score = match_job(
        job=job,
        posting=SimpleNamespace(),
        matcher=Matcher(),
        match_repo=SimpleNamespace(create=lambda **k: stored.append(k)),
        profile={},
        claim_store=pipeline._match_claim(s, job, "alice"),
    )
    assert score.discarded is True and stored == []  # nothing was written
    s.rollback()
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED  # the Skip stands


def test_an_unchanged_job_is_matched_normally(db):
    from types import SimpleNamespace

    from job_agent.orchestrator.pipeline_steps import match_job

    s, settings, _ = db
    s.add(_job(1, "", JobStatus.DISCOVERED))
    s.commit()
    job = s.query(Job).one()
    matcher = SimpleNamespace(
        match=lambda p, pr: SimpleNamespace(
            score=0.9,
            error=False,
            prefiltered=False,
            reasoning="",
            matched_skills="",
            missing_skills="",
            role_fit="",
            red_flags="",
        ),
        content_hash=lambda p, pr: "h",
    )
    stored = []
    score = match_job(
        job=job,
        posting=SimpleNamespace(),
        matcher=matcher,
        match_repo=SimpleNamespace(create=lambda **k: stored.append(k)),
        profile={},
        claim_store=pipeline._match_claim(s, job, "alice"),
    )
    assert getattr(score, "discarded", False) is False and len(stored) == 1


def test_all_countries_keeps_a_narrower_qualifier():
    from job_agent.utils.job_text import classify_remote, detect_regions

    assert detect_regions("All countries in Europe (except UK)") == ["Europe"]
    assert detect_regions("All regions of Canada") == ["Canada"]
    assert classify_remote("All countries except US", remote_board=True) == (True, [])


def test_a_skip_is_not_overwritten_on_a_cache_hit(db):
    from types import SimpleNamespace

    from job_agent.db.models import MatchResult
    from job_agent.db.repository import MatchResultRepository
    from job_agent.orchestrator.pipeline_steps import cached_match

    s, settings, _ = db
    s.add_all(
        [_job(1, "alice", JobStatus.MATCHED), _job(2, "alice", JobStatus.DISCOVERED)]
    )
    s.commit()
    first, job = s.query(Job).order_by(Job.id).all()
    s.add(MatchResult(job_id=first.id, score=0.9, content_hash="h"))
    s.commit()
    s.query(Job).filter_by(id=job.id).update({Job.status: JobStatus.SKIPPED})
    s.commit()  # the reviewer skipped it before this run stored the cached score
    matcher = SimpleNamespace(content_hash=lambda p, pr: "h")
    score = cached_match(
        job=job,
        posting=SimpleNamespace(),
        matcher=matcher,
        match_repo=MatchResultRepository(s),
        profile={},
        claim_store=pipeline._match_claim(s, job, "alice"),
    )
    assert score.discarded is True
    s.rollback()
    s.expire_all()
    assert s.query(Job).filter_by(id=job.id).one().status == JobStatus.SKIPPED
    assert s.query(MatchResult).count() == 1  # no copy was stored


def test_a_heartbeat_failure_after_generation_keeps_the_document_paths(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice")
    monkeypatch.setattr(
        apply_state,
        "heartbeat",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is busy")),
    )
    pipeline.apply_approved(settings, path)
    s.expire_all()
    app = s.query(Application).one()
    assert app.resume_path.endswith("r.pdf") and app.cover_letter_path.endswith("c.pdf")
    assert calls == []  # the click never happened


def test_the_fallback_failure_write_is_retried(db, monkeypatch):
    # The error comes from the submit step, but the inner handler's first write
    # is made to fail; the fallback outcome write itself must also be retried so
    # the unconfirmed-submission warning is not lost to one transient error.
    s, settings, path, calls = _setup_run(db, monkeypatch)
    _approved(s, "alice")
    real = apply_state.finish
    seen = {"n": 0}

    def flaky(session, attempt, **kw):
        seen["n"] += 1
        if seen["n"] <= 1:
            raise RuntimeError("database is busy")
        return real(session, attempt, **kw)

    monkeypatch.setattr(apply_state, "finish", flaky)
    monkeypatch.setattr(
        apply_state,
        "heartbeat",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("hb")),
    )
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    assert seen["n"] == 2  # one transient failure, then the retry succeeded
    s.expire_all()
    assert s.query(Application).one().status == ApplicationStatus.FAILED


def test_a_closed_posting_failure_write_is_retried(db, monkeypatch):
    s, settings, path, calls = _setup_run(db, monkeypatch, job_open=False)
    _approved(s, "alice")
    real = apply_state.finish
    seen = {"n": 0}

    def flaky(session, attempt, **kw):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("database is busy")
        return real(session, attempt, **kw)

    monkeypatch.setattr(apply_state, "finish", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    assert seen["n"] == 2 and calls == []
    s.expire_all()
    assert "Job closed" in s.query(Application).one().error_message


def test_a_full_run_with_unsaved_or_late_results_never_renders_as_plain_success():
    from job_agent.dashboard.routes import actions

    for key in ("unsaved_results", "late_submissions"):
        html = actions._render_status(
            {
                "task_id": "t",
                "name": "Run Pipeline",
                "status": "completed",
                "result": {"failed_platforms": [], "notes": [], "applied": 1, key: 1},
            }
        )
        assert "alert-warning" in html and "alert-success" not in html


def test_a_closed_posting_keeps_its_reason_when_every_first_write_fails(
    db, monkeypatch
):
    s, settings, path, calls = _setup_run(db, monkeypatch, job_open=False)
    _approved(s, "alice")
    real = apply_state.finish
    seen = {"n": 0}

    def flaky(session, attempt, **kw):
        seen["n"] += 1
        if seen["n"] <= 3:  # all three retries of the first write fail
            raise RuntimeError("database is busy")
        return real(session, attempt, **kw)

    monkeypatch.setattr(apply_state, "finish", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    s.expire_all()
    msg = s.query(Application).one().error_message
    assert msg == "Job closed before applying"  # not "database is busy"


def test_the_interrupted_cleanup_retries_the_unconfirmed_note(db, monkeypatch):
    def skip_then_interrupt(posting):
        _reviewer(
            settings,
            lambda o, r: r.transition_status(
                o.query(Job).one().id, JobStatus.SKIPPED, frozenset({A})
            ),
        )
        raise KeyboardInterrupt

    s, settings, path, calls = _setup_run(db, monkeypatch, on_apply=skip_then_interrupt)
    _approved(s, "alice")
    real = apply_state.record_unconfirmed_note
    seen = {"n": 0}

    def flaky(*a, **k):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("database is busy")
        return real(*a, **k)

    monkeypatch.setattr(apply_state, "record_unconfirmed_note", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    assert seen["n"] == 2
    s.expire_all()
    assert s.query(Application).one().error_message == apply_state.UNCONFIRMED_NOTE


def test_releasing_an_attempt_after_an_early_interrupt_is_retried(db, monkeypatch):
    def interrupt(posting):
        raise KeyboardInterrupt  # before anything was submitted

    s, settings, path, calls = _setup_run(db, monkeypatch, on_open=interrupt)
    _approved(s, "")
    real = apply_state.release
    seen = {"n": 0}

    def flaky(session, attempt):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("database is busy")
        return real(session, attempt)

    monkeypatch.setattr(apply_state, "release", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    with pytest.raises(KeyboardInterrupt):
        pipeline.apply_approved(settings, path)
    assert seen["n"] == 2
    row = _row(settings, s.query(Job).one().id)
    assert row == {"status": A, "owner": "", "attempt": None, "adopted": False}


def test_releasing_after_a_hold_stops_the_submit_is_retried(db, monkeypatch):
    def record_submission(posting):
        other = get_session(settings)
        try:
            other.add(
                Application(
                    job_id=other.query(Job).one().id,
                    status=ApplicationStatus.SUBMITTED,
                )
            )
            other.commit()
        finally:
            other.close()

    s, settings, path, calls = _setup_run(db, monkeypatch, on_open=record_submission)
    _approved(s, "alice")
    real = apply_state.release
    seen = {"n": 0}

    def flaky(session, attempt):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("database is busy")
        return real(session, attempt)

    monkeypatch.setattr(apply_state, "release", flaky)
    monkeypatch.setattr(
        "job_agent.orchestrator.pipeline_steps.time.sleep", lambda s: None
    )
    pipeline.apply_approved(settings, path)
    assert calls == [] and seen["n"] == 2
    assert _row(settings, s.query(Job).one().id)["attempt"] is None


def test_undo_of_mark_applied_restores_a_plain_pending_application(
    tmp_path, monkeypatch
):
    import json

    from job_agent.db.models import Platform

    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "alice", JobStatus.QUEUED, plat=Platform.GREENHOUSE))
    s.commit()
    jid = s.query(Job).one().id
    s.add(Application(job_id=jid, status=ApplicationStatus.PENDING, error_message=""))
    s.commit()  # an ordinary retry of an API-source job: PENDING, no message
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/mark-applied")
        undo = json.loads(r.headers["HX-Trigger"])["toast"]["undo"]
        form = {k: undo[k] for k in ("status", "from", "token")}
        assert c.post(undo["url"], data=form).status_code == 200
    s = get_session(settings)
    rows = s.query(Application).all()
    assert len(rows) == 1  # not deleted as if it were a new manual record
    assert rows[0].status == ApplicationStatus.PENDING and rows[0].applied_at is None
    assert rows[0].error_message == ""
    s.close()
    reset_engine()


def test_reapply_filters_include_unassigned_covers_whitespace_owners(db):
    from job_agent.db.models import Platform  # noqa: F401
    from job_agent.orchestrator.pipeline_steps import reapply_filters

    s, settings, _ = db
    s.add_all([_job(1, " \t\n ", JobStatus.MATCHED), _job(2, "bob", JobStatus.MATCHED)])
    s.commit()
    out = reapply_filters(
        s,
        {"name": "x", "search": {"country": "Germany"}},
        settings.discovery,
        profile_id="alice",
        apply=False,
        include_unassigned=True,
    )
    assert out["checked"] == 1  # the whitespace owner counts, bob's job does not
