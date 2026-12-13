"""Retry bookkeeping for jobs whose AI match failed."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from job_agent.db.models import Job, JobStatus, Platform
from job_agent.db.repository import JobRepository
from job_agent.orchestrator.pipeline import _discover_postings, _in_retry_cooldown


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _posting(i, desc=""):
    return SimpleNamespace(
        external_id=f"e{i}",
        platform=Platform.LINKEDIN,
        title=f"t{i}",
        company="c",
        location="",
        description=desc,
    )


def _job(session, i, attempts=0, ago_hours=None, desc=""):
    job = Job(
        external_id=f"e{i}",
        platform=Platform.LINKEDIN,
        title="t",
        company="c",
        description=desc,
        status=JobStatus.DISCOVERED,
        match_attempts=attempts,
        last_match_attempt_at=_now() - timedelta(hours=ago_hours)
        if ago_hours is not None
        else None,
    )
    session.add(job)
    session.commit()
    return job


def _discover(session, postings):
    driver = MagicMock()
    driver.search_jobs.return_value = postings
    return _discover_postings(
        driver, {"keywords": ["k"], "locations": [""]}, JobRepository(session)
    )


def test_cooldown_backoff():
    j = Job(match_attempts=1, last_match_attempt_at=_now() - timedelta(minutes=10))
    assert _in_retry_cooldown(j)
    j.last_match_attempt_at = _now() - timedelta(hours=2)
    assert not _in_retry_cooldown(j)
    assert not _in_retry_cooldown(Job(match_attempts=0))


def test_fresh_jobs_first_and_cooldown_skipped(db_session):
    _job(db_session, 1, attempts=3, ago_hours=5)  # retry-eligible (backoff 4h)
    _job(db_session, 2, attempts=1, ago_hours=0)  # in cooldown
    res = _discover(db_session, [_posting(1), _posting(2), _posting(3)])
    assert [p.external_id for p, _ in res] == ["e3", "e1"]


def test_retry_restores_stored_description(db_session):
    _job(db_session, 1, attempts=1, ago_hours=3, desc="stored text")
    res = _discover(db_session, [_posting(1)])
    posting, needs_detail = res[0]
    assert posting.description == "stored text"
    assert needs_detail is False


def test_db_unscored_jobs_retried_when_absent_from_search(db_session):
    _job(db_session, 1, attempts=2, ago_hours=5, desc="stored")  # absent from search
    _job(db_session, 2, attempts=1, ago_hours=0)  # cooldown
    _job(db_session, 3, desc="")  # no text and no url: unusable
    driver = MagicMock()
    driver.search_jobs.return_value = [_posting(9)]
    res = _discover_postings(
        driver,
        {"keywords": ["k"], "locations": [""]},
        JobRepository(db_session),
        platform=Platform.LINKEDIN,
        db_retry_limit=5,
    )
    assert [p.external_id for p, _ in res] == ["e9", "e1"]
    assert res[1][0].description == "stored"
    # bounded by the limit
    res = _discover_postings(
        driver,
        {"keywords": ["k"], "locations": [""]},
        JobRepository(db_session),
        platform=Platform.LINKEDIN,
        db_retry_limit=0,
    )
    assert [p.external_id for p, _ in res] == ["e9"]


def test_old_schema_db_migrated_before_first_job_select(tmp_path):
    from sqlalchemy import create_engine, select, text

    from job_agent.db import session as dbs
    from job_agent.db.models import Base

    path = tmp_path / "old.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE jobs DROP COLUMN match_attempts"))
        c.execute(text("ALTER TABLE jobs DROP COLUMN last_match_attempt_at"))
    eng.dispose()

    dbs.reset_engine()
    try:
        settings = SimpleNamespace(db_path=f"sqlite:///{path}")
        dbs.init_db(settings)
        with dbs.get_session(settings) as s:
            assert s.scalars(select(Job)).all() == []
    finally:
        dbs.reset_engine()


def test_api_discovery_reaches_past_stored_prefix(db_session):
    from job_agent.db.models import Platform as P

    def p(i):
        return SimpleNamespace(
            external_id=f"a{i}",
            platform=P.REMOTIVE,
            title=f"t{i}",
            company="c",
            location="",
            description="",
        )

    for i in range(30):
        db_session.add(
            Job(
                external_id=f"a{i}",
                platform=P.REMOTIVE,
                title="t",
                company="c",
                status=JobStatus.MATCHED,
            )
        )
    db_session.commit()
    driver = MagicMock()
    driver.platform = P.REMOTIVE
    driver.search_jobs.return_value = [p(i) for i in range(35)]
    res = _discover_postings(
        driver, {"keywords": ["k"], "locations": [""]}, JobRepository(db_session)
    )
    assert driver.search_jobs.call_args.kwargs["limit"] > 25
    assert [r[0].external_id for r in res] == [f"a{i}" for i in range(30, 35)]
