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
        external_id=f"e{i}", platform=Platform.LINKEDIN, description=desc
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
