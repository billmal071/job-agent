"""Extracted pipeline step functions — each handles one phase of the pipeline."""

from __future__ import annotations

import json

from job_agent.ai.cold_email import ColdEmailGenerator
from job_agent.ai.client import AIClient
from job_agent.ai.cover_letter import CoverLetterGenerator
from job_agent.ai.job_matcher import JobMatcher, MatchScore
from job_agent.ai.resume_tailor import ResumeTailor
from job_agent.config import Settings
from job_agent.db.models import (
    ApplicationStatus,
    Job,
    JobStatus,
    OutreachStatus,
)
from job_agent.db.repository import (
    ApplicationRepository,
    MatchResultRepository,
    OutreachRepository,
)
from job_agent.platforms.base import JobPosting, PlatformDriver
from job_agent.utils.json_helpers import parse_json_list
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


def skip_job(job: Job, reason: str) -> None:
    """Mark a job SKIPPED without an AI score, recording why (shown in the feed)."""
    job.status = JobStatus.SKIPPED
    job.skip_reason = (reason or "Skipped")[:255]
    log.info("job_prefilter_skipped", job_id=job.id, reason=job.skip_reason)


def cached_match(
    *,
    job: Job,
    posting: JobPosting,
    matcher: JobMatcher,
    match_repo: MatchResultRepository,
    profile: dict,
) -> MatchScore | None:
    """Reuse the stored score of an identical job (same prompt hash), if any.

    Costs no AI call. Returns the MatchScore after storing a copy for ``job``,
    or None when the job has never been scored with this content.
    """
    chash = matcher.content_hash(posting, profile)
    prior = match_repo.get_by_content_hash(chash)
    if prior is None or prior.job_id == job.id:
        return None
    score = MatchScore(
        score=prior.score,
        reasoning=prior.reasoning,
        matched_skills=parse_json_list(prior.matched_skills),
        missing_skills=parse_json_list(prior.missing_skills),
        role_fit=prior.role_fit,
        red_flags=parse_json_list(prior.red_flags),
    )
    _store_match(job, score, match_repo, chash)
    log.info("job_match_cache_hit", job_id=job.id, score=score.score)
    return score


def _store_match(
    job: Job, score: MatchScore, match_repo: MatchResultRepository, chash: str
) -> None:
    match_repo.create(
        job_id=job.id,
        score=score.score,
        reasoning=score.reasoning,
        matched_skills=score.matched_skills,
        missing_skills=score.missing_skills,
        role_fit=score.role_fit,
        red_flags=score.red_flags,
        content_hash=chash,
    )
    job.status = JobStatus.MATCHED


def match_job(
    *,
    job: Job,
    posting: JobPosting,
    matcher: JobMatcher,
    match_repo: MatchResultRepository,
    profile: dict,
) -> object:
    """Run AI matching on a single job. Updates job status to MATCHED and stores result.

    If matching failed (``score.error``), nothing is stored and the job stays
    DISCOVERED so a later run can retry it.
    """
    score = matcher.match(posting, profile)
    if getattr(score, "error", False) is True:
        log.warning("job_match_error_unscored", job_id=job.id, title=job.title)
        return score
    if getattr(score, "prefiltered", False) is True:
        # Decided by a cheap rule, not the AI: no fake score is stored.
        skip_job(job, score.reasoning)
        return score
    _store_match(job, score, match_repo, matcher.content_hash(posting, profile))
    log.info("job_matched", job_id=job.id, score=score.score, title=job.title)
    return score


def decide_job(job: Job, score, settings: Settings) -> str:
    """Decide what to do with a matched job based on thresholds.

    Returns: "auto_apply", "queue", or "skip".
    """
    if score.score >= settings.matching.auto_apply_threshold:
        job.status = JobStatus.AUTO_APPROVED
        log.info("job_auto_approved", job_id=job.id, score=score.score)
        return "auto_apply"
    elif score.score >= settings.matching.review_threshold:
        job.status = JobStatus.QUEUED
        log.info("job_queued", job_id=job.id, score=score.score)
        return "queue"
    else:
        job.status = JobStatus.SKIPPED
        log.info("job_skipped", job_id=job.id, score=score.score)
        return "skip"


def apply_to_job(
    *,
    job: Job,
    posting: JobPosting,
    driver: PlatformDriver,
    resume_tailor: ResumeTailor,
    cover_letter_gen: CoverLetterGenerator,
    app_repo: ApplicationRepository,
    candidate_summary: str,
    matched_skills: list[str],
) -> bool:
    """Tailor resume, generate cover letter, and apply. Returns True on success."""
    if not driver.is_job_open(posting):
        job.status = JobStatus.APPLY_FAILED
        app_repo.create_or_update(
            job_id=job.id,
            resume_path="",
            cover_letter_path="",
            status=ApplicationStatus.FAILED,
            error_message="Job closed before applying",
        )
        return False

    resume_path = resume_tailor.tailor_and_save(posting, matched_skills)

    cl_path = ""
    try:
        cl_path = cover_letter_gen.generate_and_save(
            posting, candidate_summary, matched_skills
        )
    except Exception as e:
        log.warning(
            "cover_letter_generation_failed",
            job_id=job.id,
            company=job.company,
            error=str(e),
        )

    success = driver.apply(posting, resume_path, cover_letter_path=cl_path)

    if success:
        job.status = JobStatus.APPLIED
        app_repo.create_or_update(
            job_id=job.id,
            resume_path=resume_path,
            cover_letter_path=cl_path,
            status=ApplicationStatus.SUBMITTED,
            error_message=None,
        )
        log.info("job_applied", job_id=job.id, title=job.title, company=job.company)
    else:
        job.status = JobStatus.APPLY_FAILED
        app_repo.create_or_update(
            job_id=job.id,
            resume_path=resume_path,
            cover_letter_path=cl_path,
            status=ApplicationStatus.FAILED,
            error_message="Application submission returned failure",
        )
        log.warning("job_apply_failed", job_id=job.id, title=job.title)

    return success


def generate_cold_email_draft(
    *,
    job: Job,
    ai_client: AIClient,
    settings: Settings,
    profile: dict,
    session,
) -> None:
    """Generate a cold email draft for a successfully applied job. Non-fatal on failure."""
    try:
        outreach_repo = OutreachRepository(session)
        candidate_summary = build_candidate_summary(profile)

        matched_skills = parse_json_list(
            job.match_result.matched_skills if job.match_result else None
        )

        recipient_name = "Hiring Manager"
        recipient_title = "Recruiter"

        if outreach_repo.exists_email_for_job(job.id, recipient_name):
            return

        generator = ColdEmailGenerator(ai_client, settings)
        email_data = generator.generate(
            job_title=job.title,
            company=job.company,
            recipient_name=recipient_name,
            recipient_title=recipient_title,
            matched_skills=matched_skills,
            candidate_summary=candidate_summary,
        )

        outreach_repo.create(
            platform=job.platform,
            recipient_name=recipient_name,
            recipient_title=recipient_title,
            recipient_company=job.company,
            recipient_profile_url="",
            message_type="email",
            message_text=json.dumps(email_data),
            status=OutreachStatus.DRAFTED,
            related_job_id=job.id,
        )
        log.info("cold_email_draft_generated", job_id=job.id, company=job.company)
    except Exception as e:
        log.warning(
            "cold_email_draft_failed",
            job_id=job.id,
            company=job.company,
            error=str(e),
        )


def build_candidate_summary(profile: dict) -> str:
    """Build a candidate summary string from a profile dict.

    Only facts present in the profile go in: the AI prompts treat this as the
    sole source of truth about the candidate.
    """
    parts: list[str] = []
    personal = profile.get("personal") or {}
    if full_name := personal.get("full_name"):
        parts.append(f"Name: {full_name}")
    if name := profile.get("name"):
        parts.append(f"Target Role: {name}")
    search = profile.get("search") or {}
    if exp := search.get("experience_level"):
        parts.append(f"Experience Level: {exp}")
    if country := search.get("country"):
        parts.append(f"Country (based in): {country}")
    if locs := search.get("locations"):
        parts.append(f"Locations: {', '.join(str(x) for x in locs)}")
    if remote := search.get("remote_preference"):
        parts.append(f"Remote Preference: {remote}")
    skills = profile.get("skills") or {}
    if req := skills.get("required"):
        parts.append(f"Required Skills: {', '.join(req)}")
    if pref := skills.get("preferred"):
        parts.append(f"Preferred Skills: {', '.join(pref)}")
    if salary := search.get("salary_minimum"):
        # The currency is not recorded in the profile: never assume dollars.
        parts.append(f"Minimum Salary: {salary} (currency not specified)")
    return "\n".join(parts)


def get_matched_skills_for_job(job: Job) -> list[str]:
    """Extract matched skills list from a job's match result."""
    if not job.match_result or not job.match_result.matched_skills:
        return []
    return parse_json_list(job.match_result.matched_skills)


def requeue_match_errors(session, *, apply: bool = False) -> dict[str, int]:
    """Reset jobs SKIPPED only due to the legacy match_error result.

    Targets SKIPPED jobs whose MatchResult is score 0.5 with a ``match_error``
    red flag. When ``apply`` is true the stale result is deleted and the job is
    reset to DISCOVERED so it gets rescored; otherwise nothing changes.
    """
    from sqlalchemy import select

    from job_agent.db.models import MatchResult

    rows = session.execute(
        select(Job, MatchResult)
        .join(MatchResult, MatchResult.job_id == Job.id)
        .where(Job.status == JobStatus.SKIPPED)
        .where(MatchResult.score == 0.5)
        .where(MatchResult.red_flags.contains("match_error"))
    ).all()
    if apply:
        for job, result in rows:
            session.delete(result)
            job.status = JobStatus.DISCOVERED
        session.commit()
    return {"found": len(rows), "requeued": len(rows) if apply else 0}


# Statuses a user has not acted on yet; only these are ever re-filtered.
# QUEUED is the pipeline's "awaiting your review" state (shown under To review),
# not something the user chose, so it is still re-filterable.
_UNREVIEWED = (JobStatus.DISCOVERED, JobStatus.MATCHED, JobStatus.QUEUED)


def repair_duplicated_text(session, *, apply: bool = False) -> dict[str, int]:
    """Collapse "X\\nX" duplicated title/company/location text (any status).

    Idempotent. Recomputes the dedupe key of every repaired row.
    """
    from sqlalchemy import select

    from job_agent.platforms.base import clean_text
    from job_agent.utils.job_text import dedupe_key

    repaired = 0
    dirty = False
    for job in session.execute(select(Job)).scalars():
        changed = False
        for attr in ("title", "company", "location"):
            old = getattr(job, attr) or ""
            if "\n" not in old and "\r" not in old:
                continue
            new = clean_text(old)
            if new != old:
                changed = True
                if apply:
                    setattr(job, attr, new)
        if changed:
            repaired += 1
            if apply:
                job.dedupe_key = dedupe_key(job.title, job.company, job.location)
        elif apply:
            # Legacy keys may predate text cleanup: keep them in sync so a
            # repost matches the stored row (column is not unique).
            key = dedupe_key(job.title or "", job.company or "", job.location or "")
            if job.dedupe_key is not None and job.dedupe_key != key:
                job.dedupe_key = key
                dirty = True
    if apply and (repaired or dirty):
        session.commit()
    return {"repaired": repaired}


def _projected(job):
    """Read-only view of a job as the real run would see it after text repair.

    Text is normalized with clean_text, and a stale region derived from the
    location by an older detector is recomputed. A stored region that the
    location does not explain (platform-supplied) is preserved.
    """
    from types import SimpleNamespace

    from job_agent.platforms.base import clean_text
    from job_agent.utils.job_text import detect_regions, regions_in_text

    location = clean_text(job.location or "")
    region = job.region or ""
    stored = [r.strip() for r in region.split(",") if r.strip()]
    current = detect_regions(location)
    if stored and stored != current and set(stored) <= set(regions_in_text(location)):
        region = ", ".join(current)
    return SimpleNamespace(
        title=clean_text(job.title or ""),
        location=location,
        region=region,
        remote=bool(getattr(job, "remote", False)),
    )


def reapply_filters(session, profile: dict, cfg, *, apply: bool = False) -> dict:
    """Skip stored NEW/unreviewed jobs that now fail the seniority/region filters.

    Only DISCOVERED/MATCHED/QUEUED (awaiting review), non-bookmarked jobs are
    considered; anything the user acted on (approved/applied/skipped/saved) is
    never touched.
    Idempotent: matching jobs become SKIPPED and drop out of later runs.
    """
    from sqlalchemy import select, update

    from job_agent.orchestrator.prefilter import prefilter_posting

    rows = (
        session.execute(
            select(Job)
            .where(Job.status.in_(_UNREVIEWED))
            .where(Job.bookmarked.is_(False))
            # Jobs belong to the profile that discovered them.
            .where(Job.profile_name.in_((profile.get("name", "") or "", "")))
        )
        .scalars()
        .all()
    )
    skipped = 0
    by_country: dict[str, int] = {}
    for job in rows:
        skip = prefilter_posting(_projected(job), profile, cfg)
        if skip is None:
            continue
        if apply:
            # Conditional write: never clobber a status the user changed
            # (e.g. queued) after the rows were read.
            res = session.execute(
                update(Job)
                .where(
                    Job.id == job.id,
                    Job.status.in_(_UNREVIEWED),
                    Job.bookmarked.is_(False),
                )
                .values(status=JobStatus.SKIPPED, skip_reason=skip.reason[:255])
            )
            if res.rowcount == 0:
                continue
            log.info("job_prefilter_skipped", job_id=job.id, reason=skip.reason)
        skipped += 1
        if skip.country:
            by_country[skip.country] = by_country.get(skip.country, 0) + 1
    if apply:
        session.commit()
        session.expire_all()
    return {"checked": len(rows), "skipped": skipped, "by_country": by_country}
