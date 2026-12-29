"""Extracted pipeline step functions — each handles one phase of the pipeline."""

from __future__ import annotations

import json
from pathlib import Path
import time
from types import SimpleNamespace

from job_agent.ai.cold_email import ColdEmailGenerator
from job_agent.ai.client import AIClient
from job_agent.ai.cover_letter import CoverLetterGenerator
from job_agent.ai.job_matcher import JobMatcher, MatchScore
from job_agent.ai.resume_tailor import ResumeTailor
from job_agent.config import Settings
from job_agent.db import apply_state
from job_agent.db.models import (
    Job,
    JobStatus,
    OutreachStatus,
    Platform,
)
from job_agent.db.repository import (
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
    claim_store=None,
) -> MatchScore | None:
    """Reuse the stored score of an identical job (same prompt hash), if any.

    ``claim_store`` is the same guard ``match_job`` takes: if it reports the job
    changed (a reviewer's Skip), the copy is discarded (``score.discarded``).

    Costs no AI call. Returns the MatchScore after storing a copy for ``job``,
    or None when the job has never been scored with this content.
    """
    chash = matcher.content_hash(posting, profile)
    prior = match_repo.get_by_content_hash(chash)
    if prior is None or prior.job_id == job.id:
        return None
    if claim_store is not None and not claim_store():
        log.info("job_match_discarded_job_changed", job_id=job.id)
        return SimpleNamespace(
            score=0.0, error=False, prefiltered=False, discarded=True, reasoning=""
        )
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
    claim_store=None,
) -> object:
    """Run AI matching on a single job. Updates job status to MATCHED and stores result.

    ``claim_store`` (optional) is called after the slow AI call, before anything
    is stored: it must atomically confirm the job is still the one this run
    started on (status, owner) and return False if a reviewer changed it, in
    which case the result is discarded (``score.discarded``) and nothing is
    written.

    If matching failed (``score.error``), nothing is stored and the job stays
    DISCOVERED so a later run can retry it.
    """
    score = matcher.match(posting, profile)
    if getattr(score, "error", False) is True:
        log.warning("job_match_error_unscored", job_id=job.id, title=job.title)
        return score
    if claim_store is not None and not claim_store():
        log.info("job_match_discarded_job_changed", job_id=job.id)
        return SimpleNamespace(
            score=0.0, error=False, prefiltered=False, discarded=True, reasoning=""
        )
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
        # A dry run never records a claimable decision: it stays for review.
        job.status = (
            JobStatus.QUEUED if settings.agent.dry_run else JobStatus.AUTO_APPROVED
        )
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


APPLIED = "applied"
FAILED = "failed"
SUPERSEDED = "superseded"
APPLIED_LATE = "applied_late"  # submitted, but a reviewer decision came first


def apply_to_job(
    *,
    job: Job,
    posting: JobPosting,
    driver: PlatformDriver,
    resume_tailor: ResumeTailor,
    cover_letter_gen: CoverLetterGenerator,
    session,
    attempt: apply_state.Attempt,
    candidate_summary: str,
    matched_skills: list[str],
    document_dir,
) -> str:
    """Tailor resume, generate cover letter and submit, under an apply attempt.

    ``document_dir`` (the data directory) scopes the generated files to this
    attempt, so a superseded worker sharing the directory can never overwrite
    what the current attempt uploads.

    Returns ``"applied"``, ``"failed"`` or ``"superseded"``. The outcome is
    recorded only through ``apply_state.finish`` (guarded by the attempt), so a
    reviewer's later decision is never overwritten; a superseded attempt
    submits nothing and writes nothing. If an exception escapes, the attempt is
    resolved first (recorded as a failure once the submit step began or the
    posting turned out closed, otherwise released) and the exception re-raised
    for the caller to log and alert.

    Before the external submit the attempt is re-checked (and its lease
    extended). A window between that check and the click remains: the page
    action cannot be made atomic with a database row.
    """
    resolved = False
    submission_started = False
    # Initialised before the try so every fallback route can still record the
    # documents generated so far (for example after a heartbeat failure).
    resume_path = ""
    cl_path = ""
    # The reason an outcome write is about to record. If that write fails, the
    # fallback records this reason, never the database error text.
    intended_error: str | None = None
    try:
        if not driver.is_job_open(posting):
            intended_error = "Job closed before applying"
            ok = _record_outcome(
                session, attempt, success=False, error="Job closed before applying"
            )
            resolved = True
            return FAILED if ok else SUPERSEDED

        # Always attempt-scoped: overlapping attempts never share file paths.
        base = Path(document_dir) / "attempts" / attempt.attempt_id
        doc_kwargs = {"output_dir": str(base / "resumes")}
        cl_kwargs = {"output_dir": str(base / "cover_letters")}
        resume_path = resume_tailor.tailor_and_save(
            posting, matched_skills, **doc_kwargs
        )

        cl_path = ""
        try:
            cl_path = cover_letter_gen.generate_and_save(
                posting, candidate_summary, matched_skills, **cl_kwargs
            )
        except Exception as e:
            log.warning(
                "cover_letter_generation_failed",
                job_id=job.id,
                company=job.company,
                error=str(e),
            )

        if not apply_state.heartbeat(session, attempt, lease=apply_state.SUBMIT_LEASE):
            log.info("apply_attempt_superseded", job_id=attempt.job_id)
            resolved = True
            # If a hold (not a reviewer) stopped it, free the attempt too
            # (retried; the lease would lapse anyway, so never fatal).
            try:
                _retry(lambda: apply_state.release(session, attempt), session)
            except Exception:
                log.error("attempt_release_failed", job_id=attempt.job_id)
            return SUPERSEDED

        submission_started = True
        try:
            success = driver.apply(posting, resume_path, cover_letter_path=cl_path)
        except Exception as e:
            session.rollback()
            resolved = True  # the failure below is the outcome; nothing may replace it
            try:
                recorded_failure = _record_outcome(
                    session,
                    attempt,
                    success=False,
                    resume_path=resume_path,
                    cover_letter_path=cl_path,
                    # The failure may have come after the platform accepted the
                    # application, so Retry must ask for a check first.
                    error=f"{apply_state.UNCONFIRMED_NOTE}: {e}",
                )
            except Exception as persist_error:
                raise apply_state.OutcomeNotRecorded(
                    attempt.job_id, False, persist_error
                ) from e
            if not recorded_failure:
                # Superseded meanwhile: the reviewer's decision stands, so this
                # is not this profile's failure to report.
                log.info(
                    "apply_attempt_superseded",
                    job_id=attempt.job_id,
                    submission_error=str(e)[:200],
                )
                # The click may have gone through before the error: keep the
                # warning on record, like an unconfirmed result.
                try:
                    _retry(
                        lambda: apply_state.record_unconfirmed_note(
                            session,
                            attempt,
                            resume_path=resume_path,
                            cover_letter_path=cl_path,
                        ),
                        session,
                    )
                except Exception as persist_error:
                    raise apply_state.OutcomeNotRecorded(
                        attempt.job_id, False, persist_error
                    ) from persist_error
                return SUPERSEDED
            raise

        # The outcome is known: never record the opposite or release the job,
        # even if persisting it needs a retry.
        resolved = True
        error = "" if success else "Application submission returned failure"
        if success and getattr(driver, "last_apply_confirmed", True) is False:
            # The page action finished but no confirmation was seen: not a
            # definite submission. Recorded as failed with a clear note so the
            # job can be re-checked and retried locally after looking at the
            # platform, instead of being locked in as SUBMITTED.
            success = False
            error = apply_state.UNCONFIRMED_NOTE
        try:
            recorded = _record_outcome(
                session,
                attempt,
                success=bool(success),
                resume_path=resume_path,
                cover_letter_path=cl_path,
                error=error,
            )
        except Exception as persist_error:
            raise apply_state.OutcomeNotRecorded(
                attempt.job_id, bool(success), persist_error
            ) from persist_error
        if not recorded:
            if not success:
                if error == apply_state.UNCONFIRMED_NOTE:
                    # Superseded, but the click may have gone through: keep the
                    # warning on record rather than dropping it.
                    try:
                        _retry(
                            lambda: apply_state.record_unconfirmed_note(
                                session,
                                attempt,
                                resume_path=resume_path,
                                cover_letter_path=cl_path,
                            ),
                            session,
                        )
                    except Exception as persist_error:
                        log.error(
                            "unconfirmed_note_not_recorded", job_id=attempt.job_id
                        )
                        raise apply_state.OutcomeNotRecorded(
                            attempt.job_id, False, persist_error
                        ) from persist_error
                return SUPERSEDED
            # The click succeeded but the reviewer's Skip/Undo landed first:
            # their status decision stands, the submission is still recorded.
            try:
                _retry(
                    lambda: apply_state.record_late_submission(
                        session,
                        attempt,
                        resume_path=resume_path,
                        cover_letter_path=cl_path,
                    ),
                    session,
                    retries=5,
                )
            except Exception as persist_error:
                raise apply_state.OutcomeNotRecorded(
                    attempt.job_id, True, persist_error
                ) from persist_error
            log.warning("job_submitted_after_reviewer_decision", job_id=job.id)
            return APPLIED_LATE
        if success:
            log.info("job_applied", job_id=job.id, title=job.title, company=job.company)
            return APPLIED
        log.warning("job_apply_failed", job_id=job.id, title=job.title)
        return FAILED
    except Exception as e:
        if not resolved:
            # Failed before the submit step: record it (as before) rather than
            # retrying a deterministic error on every run.
            session.rollback()
            # An error once the submit step began may follow an accepted
            # application: keep the warning even on this fallback route.
            recorded_early = _record_outcome(
                session,
                attempt,
                success=False,
                resume_path=resume_path,
                cover_letter_path=cl_path,
                error=(
                    f"{apply_state.UNCONFIRMED_NOTE}: {e}"
                    if submission_started
                    else (intended_error or str(e))
                ),
            )
            resolved = True
            if not recorded_early:
                # A reviewer superseded the attempt meanwhile: their decision
                # stands and this is not a failure to report.
                log.info(
                    "apply_attempt_superseded",
                    job_id=attempt.job_id,
                    error=str(e)[:200],
                )
                if submission_started:
                    # The click may have gone through: keep the warning, as the
                    # other superseded routes do.
                    try:
                        _retry(
                            lambda: apply_state.record_unconfirmed_note(
                                session,
                                attempt,
                                resume_path=resume_path,
                                cover_letter_path=cl_path,
                            ),
                            session,
                        )
                    except Exception as persist_error:
                        raise apply_state.OutcomeNotRecorded(
                            attempt.job_id, False, persist_error
                        ) from persist_error
                return SUPERSEDED
        raise
    finally:
        if not resolved:
            # Cleanup never replaces the exception already propagating (for
            # example a KeyboardInterrupt): every step here is best-effort.
            try:
                session.rollback()
                if submission_started:
                    # Interrupted while the submit was in flight: the outcome is
                    # unknown, so never hand the job back for another submit.
                    recorded = _record_outcome(
                        session,
                        attempt,
                        success=False,
                        resume_path=resume_path,
                        cover_letter_path=cl_path,
                        error=f"{apply_state.UNCONFIRMED_NOTE}: interrupted "
                        "during submission",
                    )
                    if not recorded:
                        # Superseded meanwhile: keep the uncertainty on record.
                        _retry(
                            lambda: apply_state.record_unconfirmed_note(
                                session,
                                attempt,
                                resume_path=resume_path,
                                cover_letter_path=cl_path,
                            ),
                            session,
                        )
                else:  # nothing was submitted
                    _retry(lambda: apply_state.release(session, attempt), session)
            except Exception:
                log.error("attempt_cleanup_failed", job_id=attempt.job_id)
                try:
                    session.rollback()
                except Exception:
                    pass


def _retry(fn, session, retries: int = 3):
    """Run ``fn`` with rollbacks and backoff between attempts (transient locks)."""
    for n in range(retries):
        try:
            return fn()
        except Exception:
            session.rollback()
            if n == retries - 1:
                raise
            time.sleep(0.5 * (n + 1))


def _record_outcome(session, attempt, *, retries: int = 3, **outcome) -> bool:
    """``finish`` with retries: a known submission result must not be lost."""
    for n in range(retries):
        try:
            return apply_state.finish(session, attempt, **outcome)
        except Exception:
            session.rollback()
            if n == retries - 1:
                log.error(
                    "apply_outcome_not_recorded",
                    job_id=attempt.job_id,
                    detail="submitted, but the result could not be saved",
                )
                raise
            time.sleep(0.5 * (n + 1))  # ride out a transient database lock
    return False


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
        try:
            session.rollback()  # a failed insert must not poison the next write
        except Exception:
            pass
        log.warning(
            "cold_email_draft_failed",
            job_id=job.id,
            company=job.company,
            error=str(e),
        )


def build_candidate_summary(profile: dict) -> str:
    """Build a candidate summary string from a profile dict."""
    parts: list[str] = []
    if name := profile.get("name"):
        parts.append(f"Target Role: {name}")
    search = profile.get("search", {})
    if exp := search.get("experience_level"):
        parts.append(f"Experience Level: {exp}")
    skills = profile.get("skills", {})
    if req := skills.get("required"):
        parts.append(f"Required Skills: {', '.join(req)}")
    if pref := skills.get("preferred"):
        parts.append(f"Preferred Skills: {', '.join(pref)}")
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
_UNREVIEWED = (JobStatus.DISCOVERED, JobStatus.MATCHED)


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
                job.dedupe_key = dedupe_key(
                    job.title or "", job.company or "", job.location or ""
                )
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
        title=clean_text(job.title or ""), location=location, region=region
    )


def reapply_filters(
    session,
    profile: dict,
    cfg,
    *,
    profile_id: str,
    apply: bool = False,
    include_unassigned: bool = False,
    platforms=None,
) -> dict[str, int]:
    """Skip stored NEW/unreviewed jobs that now fail the seniority/region filters.

    Only DISCOVERED/MATCHED, non-bookmarked jobs are considered; anything the
    user acted on (queued/approved/applied/skipped/saved) is never touched.
    Idempotent: matching jobs become SKIPPED and drop out of later runs.

    Only rows owned by this profile are considered. Unassigned rows (empty
    profile_name, e.g. from the standalone ``search`` command) belong to no
    profile yet, and SKIPPED is irreversible for later runs, so they are left
    alone unless ``include_unassigned`` is set explicitly.

    ``platforms`` (platform names or ``Platform`` members) limits the sweep to
    those platforms; ``None`` covers every platform.
    """
    from sqlalchemy import select, update

    from job_agent.orchestrator.prefilter import prefilter_posting

    # Ownership is the profile *file* id, never the YAML display name.
    from sqlalchemy import or_

    owner_parts = []
    if profile_id:
        owner_parts.append(Job.profile_name == profile_id)
    if include_unassigned:
        # the same "blank" as selection and claims (whitespace-only included)
        owner_parts.append(apply_state.blank_sql(Job.profile_name))
    if not owner_parts:
        # No profile id: owns nothing it could prove; touch nothing.
        return {"checked": 0, "skipped": 0}
    owner_clause = or_(*owner_parts)
    scope = None
    if platforms is not None:
        scope = [p if isinstance(p, Platform) else Platform(p) for p in platforms]
        if not scope:
            return {"checked": 0, "skipped": 0}
    stmt = (
        select(Job)
        .where(Job.status.in_(_UNREVIEWED))
        .where(Job.bookmarked.is_(False))
        # Jobs belong to the profile that discovered them.
        .where(owner_clause)
    )
    if scope is not None:
        stmt = stmt.where(Job.platform.in_(scope))
    rows = session.execute(stmt).scalars().all()
    skipped = 0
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
                    owner_clause,
                    *([Job.platform.in_(scope)] if scope is not None else []),
                )
                .values(status=JobStatus.SKIPPED, skip_reason=skip.reason[:255])
            )
            if res.rowcount == 0:
                continue
            log.info("job_prefilter_skipped", job_id=job.id, reason=skip.reason)
        skipped += 1
    if apply:
        session.commit()
        session.expire_all()
    return {"checked": len(rows), "skipped": skipped}
