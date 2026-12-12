"""API-source jobs are excluded from the approved queue and never auto-applied."""

from __future__ import annotations

from unittest.mock import MagicMock

from job_agent.db.models import JobStatus, Platform
from job_agent.db.repository import JobRepository
from job_agent.orchestrator import pipeline


def _mk(repo, ext, platform):
    job = repo.create(
        external_id=ext, platform=platform, title="t", company="c", url=f"u{ext}"
    )
    job.status = JobStatus.APPROVED
    return job


def test_list_by_status_excludes_api_platforms_before_limit(db_session):
    repo = JobRepository(db_session)
    browser = _mk(repo, "old", Platform.LINKEDIN)
    for i in range(5):
        _mk(repo, f"api{i}", Platform.LEVER)
    db_session.commit()
    jobs = repo.list_by_status(
        JobStatus.APPROVED, limit=2, exclude_platforms=pipeline._API_PLATFORM_ENUMS
    )
    assert [j.id for j in jobs] == [browser.id]


def test_process_approved_queue_counts_api_jobs_as_skipped(settings):
    jobs = [MagicMock(platform=Platform.LEVER) for _ in range(3)]
    stats = {"skipped": 0}
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=MagicMock(),
        app_repo=MagicMock(),
        ai_client=MagicMock(),
        resume_tailor=MagicMock(),
        cover_letter_gen=MagicMock(),
        candidate_summary="",
        profile={},
        stats=stats,
    )
    assert stats["skipped"] == 3
