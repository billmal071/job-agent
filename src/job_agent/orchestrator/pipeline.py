"""Discovery → Dedup → Match → Decide → Apply pipeline."""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update

from job_agent.ai.client import AIClient
from job_agent.ai.cover_letter import CoverLetterGenerator
from job_agent.ai.job_matcher import JobMatcher
from job_agent.ai.resume_tailor import ResumeTailor
from job_agent.browser.manager import BrowserManager
from job_agent.config import (
    DiscoveryConfig,
    Settings,
    load_profile,
    profile_id_from_path,
)
from job_agent.db import apply_state
from job_agent.db.models import (
    RUN_KIND_APPLY_APPROVED,
    Job,
    JobStatus,
    MatchResult,
    Platform,
    RunStatus,
)
from job_agent.db.repository import (
    AgentRunRepository,
    ApplicationRepository,
    CredentialRepository,
    JobRepository,
    MatchResultRepository,
)
from job_agent.db.session import get_session
from job_agent.platforms.api.base import is_api_platform
from job_agent.orchestrator.prefilter import prefilter_posting
from job_agent.orchestrator.pipeline_steps import (
    skip_job,
    apply_to_job,
    build_candidate_summary,
    decide_job,
    generate_cold_email_draft,
    get_matched_skills_for_job,
    match_job,
    cached_match,
    reapply_filters,
    repair_duplicated_text,
)
from job_agent.notifications.service import AlertCollector
from job_agent.platforms.base import JobPosting, PlatformDriver
from job_agent.platforms.linkedin.driver import LinkedInDriver
from job_agent.utils.crypto import decrypt
from job_agent.utils.job_text import extract_salary, dedupe_key, detect_regions
from job_agent.utils.logging import bind_contextvars, get_logger

log = get_logger(__name__)


_API_PLATFORM_ENUMS = [p for p in Platform if is_api_platform(p.value)]


class AIBudget:
    """Per-run AI call budget shared by every platform.

    Fairness: each platform may use at most its equal share of what is left
    (``ceil(remaining / platforms_left)``), so one busy source cannot starve
    the others; whatever a platform leaves unused rolls over to later ones.
    """

    def __init__(self, total: int):
        self.total = max(0, int(total))
        self.used = 0
        # Set when the AI circuit breaker trips; later platforms skip AI.
        self.tripped = False
        # Consecutive failed AI calls across platforms (reset by a success).
        self.fail_streak = 0

    @property
    def remaining(self) -> int:
        return 0 if self.tripped else max(0, self.total - self.used)

    def share(self, platforms_left: int) -> int:
        return math.ceil(self.remaining / max(1, platforms_left))

    def charge(self, n: int) -> None:
        self.used += max(0, n)


_PLATFORM_LABELS = {
    "linkedin": "LinkedIn",
    "ziprecruiter": "ZipRecruiter",
}


def _tally(stats: dict) -> int:
    return stats["applied"] + stats["failed"] + stats["skipped"]


def _jobs_phrase(n: int) -> str:
    return f"{n} job" if n == 1 else f"{n} jobs"


def run_outcome(stats: dict) -> tuple[str, str]:
    """Classify a finished run: ("completed" | "failed", message).

    Every AI call failing means the run did nothing useful: FAILED. Partial
    failures stay COMPLETED but carry "Completed with N errors".
    """
    errors = int(stats.get("errors", 0))
    attempts = int(stats.get("ai_attempts", 0))
    trips = int(stats.get("circuit_breaker_trips", 0))
    notes = [n for n in (stats.get("notes") or []) if n]
    note = (
        "; AI circuit breaker tripped, remaining jobs left unscored for retry"
        if trips
        else ""
    )
    note += "".join(f"; {n}" for n in notes)
    failed_plats = stats.get("failed_platforms") or []
    if failed_plats and int(stats.get("searched_platforms", 0)) == 0:
        # Nothing was searched at all: not a (successful) empty search.
        return (
            "failed",
            f"No platforms searched: {', '.join(failed_plats)} failed before "
            f"discovery{note}",
        )
    if attempts > 0 and errors >= attempts:
        return (
            "failed",
            f"AI provider unavailable: {errors}/{attempts} calls failed{note}",
        )
    if errors > 0 or trips:
        plural = "error" if errors == 1 else "errors"
        return "completed", f"Completed with {errors} {plural}{note}"
    if notes:
        plural = "warning" if len(notes) == 1 else "warnings"
        return "completed", f"Completed with {len(notes)} {plural}{note}"
    return "completed", ""


def _job_extras(posting: JobPosting) -> dict:
    """Derived Job columns: region restriction and dedupe key."""
    region = getattr(posting, "region", "") or ", ".join(
        detect_regions(posting.location)
    )
    return {
        "region": region,
        "dedupe_key": dedupe_key(posting.title, posting.company, posting.location),
        "posted_at": getattr(posting, "posted_at", None),
    }


def _open_browser(platform_name: str, settings: Settings):
    """Browser context for a platform; API-only sources need no browser."""
    if is_api_platform(platform_name):
        return nullcontext(None)
    return BrowserManager(settings, **_resolve_browser_opts(platform_name, settings))


def _resolve_browser_opts(platform_name: str, settings: Settings) -> dict:
    """Resolve per-platform browser options (use_camoufox, use_cdp)."""
    plat_cfg = getattr(settings.platforms, platform_name, None)
    opts: dict = {}
    if plat_cfg:
        if plat_cfg.use_cdp:
            opts["use_cdp"] = True
        if plat_cfg.use_camoufox is not None:
            opts["use_camoufox"] = plat_cfg.use_camoufox
    return opts


def get_platform_driver(
    platform_name: str, settings: Settings, browser_manager: BrowserManager | None
) -> PlatformDriver:
    """Factory for platform drivers."""
    from job_agent.platforms.indeed.driver import IndeedDriver
    from job_agent.platforms.glassdoor.driver import GlassdoorDriver
    from job_agent.platforms.ziprecruiter.driver import ZipRecruiterDriver
    from job_agent.platforms.dice.driver import DiceDriver
    from job_agent.platforms.wellfound.driver import WellfoundDriver

    from job_agent.platforms.api.aggregators import (
        ArbeitnowSource,
        RemoteOKSource,
        RemotiveSource,
        WeWorkRemotelySource,
    )
    from job_agent.platforms.api.boards import (
        AshbySource,
        GreenhouseSource,
        LeverSource,
    )

    drivers = {
        "greenhouse": lambda: GreenhouseSource(settings),
        "lever": lambda: LeverSource(settings),
        "ashby": lambda: AshbySource(settings),
        "remotive": lambda: RemotiveSource(settings),
        "arbeitnow": lambda: ArbeitnowSource(settings),
        "remoteok": lambda: RemoteOKSource(settings),
        "weworkremotely": lambda: WeWorkRemotelySource(settings),
        "linkedin": lambda: LinkedInDriver(settings, browser_manager),
        "indeed": lambda: IndeedDriver(settings, browser_manager),
        "glassdoor": lambda: GlassdoorDriver(settings, browser_manager),
        "ziprecruiter": lambda: ZipRecruiterDriver(settings, browser_manager),
        "dice": lambda: DiceDriver(settings, browser_manager),
        "wellfound": lambda: WellfoundDriver(settings, browser_manager),
    }
    factory = drivers.get(platform_name)
    if not factory:
        raise ValueError(f"Unsupported platform: {platform_name}")
    return factory()


def prefetch_api_sources(
    settings: Settings, platforms: list[str]
) -> tuple[dict[str, PlatformDriver], dict[str, str]]:
    """Load every keyless API source's feed concurrently.

    Each source has its own host and rate limiter, so they run in parallel
    with failure isolation and a per-source wall-clock timeout
    (``discovery.source_timeout_seconds``). Returns ``(ready_drivers, errors)``;
    the drivers hold the loaded feed so later keyword searches are local.
    """
    names = [p for p in platforms if is_api_platform(p)]
    if not names:
        return {}, {}
    timeout = settings.discovery.source_timeout_seconds
    drivers: dict[str, PlatformDriver] = {}
    errors: dict[str, str] = {}
    pool = ThreadPoolExecutor(max_workers=len(names), thread_name_prefix="feed")
    futures = {}
    try:
        for name in names:
            try:
                drivers[name] = get_platform_driver(name, settings, None)
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"[:200]
                continue
            fetch = getattr(drivers[name], "prefetch", None)
            if fetch is not None:
                futures[pool.submit(fetch)] = name
        done, pending = wait(futures, timeout=timeout)
        for fut in done:
            name = futures[fut]
            try:
                n = fut.result()
                log.info("feed_prefetched", platform=name, postings=n)
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"[:200]
        for fut in pending:
            errors[futures[fut]] = f"timed out after {timeout}s"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for name in errors:
        driver = drivers.pop(name, None)
        if driver is not None:
            try:
                driver.close()
            except Exception:  # pragma: no cover - best effort
                pass
        log.warning("feed_prefetch_failed", platform=name, error=errors[name])
    return drivers, errors


def _login_driver(
    driver: PlatformDriver,
    platform_name: str,
    session,
    ai_client: AIClient,
    profile: dict,
) -> bool:
    """Login the driver using stored credentials. Returns False if no credentials found."""
    if is_api_platform(platform_name):
        driver.login("", "")
        return True
    cred = CredentialRepository(session).get(Platform(platform_name))
    if not cred:
        log.warning("no_credentials", platform=platform_name)
        return False
    driver.login(cred.username, decrypt(cred.encrypted_password))
    if hasattr(driver, "set_ai_context"):
        driver.set_ai_context(ai_client, profile)
    return True


def _owned_by_other(job, profile_id: str) -> bool:
    """A stored row owned by a different profile (blank rows stay eligible)."""
    owner = getattr(job, "profile_name", "") or ""
    # strip() only decides "blank"; a nonblank owner is compared exactly
    return bool(profile_id and owner.strip() and owner != profile_id)


def _discover_postings(
    driver: PlatformDriver,
    search: dict,
    job_repo: JobRepository,
    platform: Platform | None = None,
    db_retry_limit: int = 0,
    discovery: DiscoveryConfig | None = None,
    seen_keys: set[str] | None = None,
    counters: dict | None = None,
    profile_id: str = "",
) -> list[tuple[JobPosting, bool]]:
    """Discover job postings for all keywords/locations. Returns list of (posting, needs_detail).

    When ``platform`` and ``db_retry_limit`` are given, unscored DISCOVERED jobs
    stored for that platform (e.g. reset by ``requeue-match-errors``) are also
    retried even if they no longer appear in the current search results.

    With ``discovery.dedupe`` (default) near-duplicate postings (company +
    normalised title + location) are dropped: within this call, against
    ``seen_keys`` (shared across platforms by the caller) and against stored
    jobs. Drops are tallied in ``counters["duplicates"]``.
    """
    dedupe = (discovery or DiscoveryConfig()).dedupe
    if seen_keys is None:
        seen_keys = set()
    if counters is None:
        counters = {}
    results: list[tuple[JobPosting, bool]] = []
    retries: list[tuple[int, JobPosting]] = []
    seen_ids: set = set()
    consecutive_search_failures = 0
    # API sources return a stable list; fetch deeper so already-stored jobs do
    # not hide new ones beyond the first page. New postings are still capped
    # at 25 per query below.
    fetch_limit = 500 if is_api_platform(driver.platform.value) else 25

    for kw in search.get("keywords", []):
        if consecutive_search_failures >= 3:
            log.error("too_many_search_failures_stopping_discovery")
            break
        for loc in search.get("locations", [""]):
            try:
                postings = driver.search_jobs(
                    query=kw,
                    location=loc,
                    remote=search.get("remote_preference", "") == "remote_only",
                    experience_level=search.get("experience_level", ""),
                    limit=fetch_limit,
                )
                consecutive_search_failures = 0
            except Exception as e:
                consecutive_search_failures += 1
                log.warning(
                    "search_failed",
                    query=kw,
                    location=loc,
                    error=str(e)[:200],
                )
                continue

            new_this_query = 0
            for posting in postings:
                key = (posting.external_id, posting.platform)
                if key in seen_ids:
                    continue
                existing = job_repo.get_by_external_id(
                    posting.external_id, posting.platform
                )
                # Jobs left unscored (AI error / quota) are retried
                if existing is not None:
                    if not (
                        existing.status == JobStatus.DISCOVERED
                        and existing.match_result is None
                    ):
                        continue
                    if _in_retry_cooldown(existing):
                        continue
                    if _owned_by_other(existing, profile_id):
                        continue
                    # Matching uses the posting, so restore the stored text.
                    if not posting.description and existing.description:
                        posting.description = existing.description
                    retries.append((existing.match_attempts or 0, posting))
                    seen_ids.add(key)
                    seen_keys.add(
                        dedupe_key(posting.title, posting.company, posting.location)
                    )
                    continue
                if new_this_query >= 25:
                    continue
                if dedupe:
                    dkey = dedupe_key(posting.title, posting.company, posting.location)
                    if dkey in seen_keys or job_repo.find_by_dedupe_key(
                        dkey, exclude=(posting.external_id, posting.platform)
                    ):
                        counters["duplicates"] = counters.get("duplicates", 0) + 1
                        seen_ids.add(key)
                        log.info(
                            "duplicate_posting_skipped",
                            title=posting.title,
                            company=posting.company,
                        )
                        continue
                    seen_keys.add(dkey)
                new_this_query += 1
                seen_ids.add(key)
                results.append((posting, not posting.description))

    if platform is not None and db_retry_limit > 0:
        stored = job_repo.session.scalars(
            select(Job)
            .outerjoin(MatchResult, MatchResult.job_id == Job.id)
            .where(
                Job.platform == platform,
                Job.status == JobStatus.DISCOVERED,
                MatchResult.id.is_(None),
            )
            .order_by(Job.match_attempts, Job.discovered_at)
        ).all()
        db_added = 0
        for j in stored:
            if db_added >= db_retry_limit:
                break
            if (j.external_id, j.platform) in seen_ids or _in_retry_cooldown(j):
                continue
            if _owned_by_other(j, profile_id):
                continue
            if not (j.description or j.url):
                continue
            retries.append(
                (
                    j.match_attempts or 0,
                    JobPosting(
                        external_id=j.external_id,
                        platform=j.platform,
                        title=j.title,
                        company=j.company,
                        location=j.location or "",
                        description=j.description or "",
                        url=j.url or "",
                        salary=j.salary,
                        easy_apply=bool(j.easy_apply),
                        remote=bool(j.remote),
                    ),
                )
            )
            seen_ids.add((j.external_id, j.platform))
            db_added += 1

    # Fresh jobs first; persistently failing retries go last (fewest attempts first)
    retries.sort(key=lambda r: r[0])
    results.extend((p, not p.description) for _, p in retries)
    return results


def _in_retry_cooldown(job: Job) -> bool:
    """True if a job's last failed match was too recent (exponential backoff)."""
    attempts = job.match_attempts or 0
    last = job.last_match_attempt_at
    if attempts <= 0 or last is None:
        return False
    if last.tzinfo is not None:
        last = last.astimezone(timezone.utc).replace(tzinfo=None)
    backoff = timedelta(hours=min(24, 2 ** (attempts - 1)))
    return datetime.now(timezone.utc).replace(tzinfo=None) - last < backoff


def _failure_reason(exc: BaseException) -> str:
    """Bounded single-line reason (call logs may carry typed values)."""
    first = (str(exc).splitlines() or [""])[0].strip(": ")[:200]
    return first or type(exc).__name__


def _begin_attempt(session, job: Job, owner: str, profile_id: str, statuses=None):
    """Claim an approval for this worker (see ``db.apply_state``), or None.

    ``owner`` is the owner captured when the job was selected; the claim
    succeeds only if the row still has it, is still approved and nobody else
    is mid-submit. Commits at once: no write transaction spans the slow work.
    """
    kwargs = {} if statuses is None else {"statuses": statuses}
    attempt = apply_state.claim(
        session, job.id, expected_owner=owner, profile_id=profile_id, **kwargs
    )
    if attempt is None and apply_state.reconcile_submitted(session, job.id):
        log.warning("job_already_submitted", job_id=job.id)  # shown as applied now
    elif attempt is None and session.scalar(
        select(Job.id).where(Job.id == job.id, apply_state.has_standing_warning())
    ):
        log.warning("approval_blocked_by_unconfirmed_warning", job_id=job.id)
    return attempt


def _prepare_submission(job: Job) -> tuple[JobPosting, list[str]]:
    """Everything fallible that precedes a submit, done before claiming the job."""
    posting = JobPosting(
        external_id=job.external_id,
        platform=job.platform,
        title=job.title,
        company=job.company,
        location=job.location,
        description=job.description or "",
        url=job.url,
        easy_apply=True,
        remote=job.remote,
        salary=job.salary,
    )
    return posting, get_matched_skills_for_job(job)


def _note_failure(stats: dict, job, reason: str) -> None:
    try:
        what = f"{job.title} at {job.company}"
    except Exception:  # detached or expired row
        what = "a job"
    stats.setdefault("failures", []).append(
        f"{what}: {reason or 'no reason recorded'}"[:240]
    )


def _recorded_failure(session, job) -> str:
    """The recorded error of a failed apply, for its alert ("" if unknown)."""
    try:
        app = ApplicationRepository(session).get_by_job_id(job.id)
        return ((app.error_message if app else "") or "")[:200]
    except Exception:
        return ""


def _draft_after_submit(**kwargs) -> None:
    """Optional follow-up that must never turn a recorded submit into a failure."""
    try:
        generate_cold_email_draft(**kwargs)
    except Exception as e:
        session = kwargs.get("session")
        if session is not None:
            try:
                session.rollback()  # leave the shared session usable
            except Exception:
                pass
        log.warning("cold_email_draft_failed", error=str(e))


def _late_submission(job, stats: dict) -> tuple[str, str]:
    """Report a confirmed submit that a reviewer's Skip/Undo overtook.

    The reviewer's decision stands and the application is recorded as
    submitted; the run says so, since a later approval could submit again.
    """
    stats["applied"] += 1
    stats["late_submissions"] = stats.get("late_submissions", 0) + 1
    if "notes" in stats:
        stats["notes"].append(
            f"job {job.id}: submitted before a Skip/Undo took effect; the "
            "reviewer's decision was kept (see Applications)"
        )
    return ("auto_applied", "submitted before your Skip/Undo took effect")


def _outcome_unsaved(exc, stats: dict) -> tuple[str, str]:
    """Count and describe a submit whose result could not be saved.

    The submission itself is reported as what it was (applied or failed); the
    adopted-owner counter is untouched because the owner stays with the held
    attempt.
    """
    log.error(
        "submission_outcome_not_recorded",
        job_id=exc.job_id,
        submitted=exc.success,
        cause=str(exc.cause)[:200] if exc.cause else "",
    )
    stats["unsaved_results"] = stats.get("unsaved_results", 0) + 1
    if "notes" in stats:  # a full Run: also shows in the run notes and warnings
        stats["notes"].append(
            f"job {exc.job_id}: "
            + (
                "submitted but the result could not be saved; check the platform "
                "before running again"
                if exc.success
                else "submission failed and the result could not be saved"
            )
        )
    if exc.success:
        stats["applied"] += 1
        return ("auto_applied", "result not saved")
    stats["failed"] = stats.get("failed", 0) + 1
    return ("failed", "result not saved")


def _selected(jobs: list[Job]) -> dict[int, str]:
    return {j.id: apply_state.effective_owner(j) for j in jobs}


def _process_approved_queue(
    *,
    approved_jobs: list[Job],
    settings: Settings,
    session,
    app_repo: ApplicationRepository,
    ai_client: AIClient,
    resume_tailor: ResumeTailor,
    cover_letter_gen: CoverLetterGenerator,
    candidate_summary: str,
    profile: dict,
    stats: dict,
    alerts: AlertCollector | None = None,
    profile_id: str = "",
) -> dict[str, str]:
    """Process all APPROVED jobs grouped by platform, each with its own browser.

    Returns {platform: reason} for platforms whose jobs could not be attempted
    (no credentials, browser/login failure); absent platforms were processed.
    """
    errors: dict[str, str] = {}
    if not approved_jobs:
        return errors

    log.info("processing_approved_jobs", count=len(approved_jobs))
    loaded = _selected(approved_jobs)  # owners as selected, before any cleanup
    if not settings.agent.dry_run:
        apply_state.release_expired(session)  # a dry run never writes

    by_platform: dict[str, list[Job]] = {}
    for job in approved_jobs:
        by_platform.setdefault(job.platform.value, []).append(job)

    for plat, jobs in by_platform.items():
        bind_contextvars(platform=plat)
        if is_api_platform(plat):
            log.info("api_source_manual_apply_skipped", count=len(jobs))
            stats["skipped"] += len(jobs)
            continue
        cred = CredentialRepository(session).get(Platform(plat))
        if not cred:
            log.warning("no_credentials_for_approved")
            errors[plat] = "no credentials"
            continue

        try:
            with _open_browser(plat, settings) as browser:
                driver = get_platform_driver(plat, settings, browser)
                driver.login(cred.username, decrypt(cred.encrypted_password))
                if hasattr(driver, "set_ai_context"):
                    driver.set_ai_context(ai_client, profile)

                for job in jobs:
                    bind_contextvars(job_id=job.id)
                    pending: tuple[str, str] | None = None
                    if settings.agent.dry_run:
                        # A dry run never writes review or application state.
                        log.info("dry_run_approved", title=job.title)
                        stats["applied"] += 1
                        continue

                    # Ownership is authorization the profile must still hold at
                    # submit time; an Undo, Skip or re-approval during login
                    # invalidates the selection.
                    owner = loaded[job.id]
                    try:
                        posting, matched_skills = _prepare_submission(job)
                    except Exception as e:
                        session.rollback()  # a failed read must not poison the next claim
                        # Nothing was claimed: the job stays approved.
                        log.error(
                            "approved_job_prepare_failed", job_id=job.id, error=str(e)
                        )
                        note = (
                            f"{job.title}: could not be prepared ({type(e).__name__})"
                        )
                        stats.setdefault("notes", []).append(note)
                        if alerts is not None:
                            alerts.add_job("failed", job, error=type(e).__name__)
                        continue
                    attempt = _begin_attempt(session, job, owner, profile_id or owner)
                    if attempt is None:
                        log.info("approved_job_no_longer_current")
                        stats["skipped"] += 1
                        continue
                    try:
                        result = apply_to_job(
                            job=job,
                            posting=posting,
                            driver=driver,
                            resume_tailor=resume_tailor,
                            cover_letter_gen=cover_letter_gen,
                            session=session,
                            attempt=attempt,
                            candidate_summary=candidate_summary,
                            matched_skills=matched_skills,
                            document_dir=settings.data_dir,
                        )
                        if result == "applied_late":
                            pending = _late_submission(job, stats)
                        elif result == "superseded":
                            log.info("approved_job_superseded", job_id=job.id)
                            stats["skipped"] += 1
                        else:
                            ok = result == "applied"
                            pending = (
                                ("auto_applied", "")
                                if ok
                                else ("failed", _recorded_failure(session, job))
                            )
                            if ok:
                                stats["applied"] += 1
                                log.info(
                                    "approved_job_applied",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                )
                                _draft_after_submit(
                                    job=job,
                                    ai_client=ai_client,
                                    settings=settings,
                                    profile=profile,
                                    session=session,
                                )
                            else:
                                log.warning(
                                    "approved_job_apply_failed",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                    platform=plat,
                                )
                    except apply_state.OutcomeNotRecorded as e:
                        pending = _outcome_unsaved(e, stats)
                    except Exception as e:
                        # apply_to_job already resolved the attempt.
                        log.error(
                            "approved_job_error",
                            job_id=job.id,
                            title=job.title,
                            company=job.company,
                            platform=plat,
                            error=str(e),
                        )
                        pending = ("failed", type(e).__name__)

                    session.commit()
                    if alerts is not None and pending:
                        alerts.add_job(pending[0], job, error=pending[1])

                driver.close()
        except Exception as e:
            session.rollback()  # a failed statement must not poison the next platform
            log.error("approved_platform_error", platform=plat, error=str(e))
            errors[plat] = _failure_reason(e)
    return errors


def discover_jobs(
    settings: Settings,
    platform_name: str,
    query: str,
    location: str = "",
    limit: int = 25,
) -> list[Job]:
    """Discover and store jobs from a platform."""
    session = get_session(settings)
    job_repo = JobRepository(session)

    try:
        with _open_browser(platform_name, settings) as browser, ExitStack() as stack:
            driver = get_platform_driver(platform_name, settings, browser)
            stack.callback(driver.close)

            if is_api_platform(platform_name):
                driver.login("", "")
            else:
                cred = CredentialRepository(session).get(Platform(platform_name))
                if not cred:
                    raise RuntimeError(
                        f"No credentials for {platform_name}. Run: job-agent add-credential {platform_name}"
                    )

                driver.login(cred.username, decrypt(cred.encrypted_password))

            # Search
            postings = driver.search_jobs(query=query, location=location, limit=limit)

            # Store in DB (dedup)
            stored: list[Job] = []
            for posting in postings:
                if not job_repo.exists(posting.external_id, posting.platform):
                    # Check cross-platform duplicate
                    extras = _job_extras(posting)
                    duplicate_of = (
                        job_repo.find_by_dedupe_key(
                            extras["dedupe_key"],
                            exclude=(posting.external_id, posting.platform),
                        )
                        if settings.discovery.dedupe
                        else None
                    )
                    job = job_repo.create(
                        external_id=posting.external_id,
                        platform=posting.platform,
                        title=posting.title,
                        company=posting.company,
                        location=posting.location,
                        description=posting.description,
                        url=posting.url,
                        salary=posting.salary or extract_salary(posting.description),
                        easy_apply=posting.easy_apply,
                        remote=posting.remote,
                        duplicate_of_id=duplicate_of.id if duplicate_of else None,
                        **extras,
                    )
                    if duplicate_of:
                        job.status = JobStatus.REJECTED
                        log.info(
                            "job_duplicate_skipped",
                            title=job.title,
                            company=job.company,
                            original_platform=duplicate_of.platform.value,
                        )
                    else:
                        stored.append(job)
                        log.info("job_discovered", title=job.title, company=job.company)

            session.commit()

        log.info("discovery_complete", total=len(postings), new=len(stored))
        return stored

    except Exception as e:
        session.rollback()
        log.error("discovery_failed", error=str(e))
        raise
    finally:
        session.close()


def run_pipeline(
    settings: Settings,
    profile_path: str,
    platform_name: str | None = None,
    *,
    discover_only: bool = False,
    on_progress=None,
) -> dict[str, int]:
    """Run the full discover → match → decide → apply pipeline.

    ``on_progress`` (optional) receives ``{"phase": str, "platforms": {name: text},
    "warnings": [str]}`` snapshots so a UI can show per-platform status.
    """
    profile = load_profile(profile_path)
    profile_id = profile_id_from_path(profile_path)
    search = profile.get("search", {})
    stats = {
        "discovered": 0,
        "matched": 0,
        "applied": 0,
        "queued": 0,
        "skipped": 0,
        "errors": 0,
        # AI match calls attempted / circuit-breaker trips / near-duplicates
        # dropped; used to classify the run (see run_outcome).
        "ai_attempts": 0,
        "circuit_breaker_trips": 0,
        "duplicates": 0,
        # Non-fatal problems (unavailable sources/providers) shown on the run.
        "notes": [],
        # Platforms that failed before discovery (browser/login/feed) and the
        # count that actually reached discovery; see run_outcome.
        "failed_platforms": [],
        "searched_platforms": 0,
    }
    budget = AIBudget(settings.matching.max_ai_calls_per_run)
    seen_keys: set[str] = set()
    dup_counters: dict = {}

    platforms_to_run = []
    if platform_name:
        platforms_to_run = [platform_name]
    else:
        for p in [pl.value for pl in Platform]:
            cfg = getattr(settings.platforms, p)
            if cfg.enabled:
                platforms_to_run.append(p)

    plat_status: dict[str, str] = {p: "waiting" for p in platforms_to_run}
    warnings: list[str] = []

    def emit(plat: str | None = None, text: str | None = None) -> None:
        if plat is not None and text is not None:
            plat_status[plat] = text
        if on_progress is None:
            return
        try:
            on_progress(
                {
                    "phase": f"{plat}: {text}" if plat else "",
                    "platforms": dict(plat_status),
                    "warnings": list(warnings),
                }
            )
        except Exception:  # progress reporting must never break the run
            log.debug("progress_callback_failed")

    failed: set[str] = set()  # platforms that failed before discovery
    searched: set[str] = set()  # platforms that reached discovery

    def _mark_failed(plat: str) -> None:
        # A platform failing on a catch-up sweep already searched earlier.
        if plat not in searched and plat not in failed:
            failed.add(plat)
            stats["failed_platforms"].append(plat)

    emit()

    session = get_session(settings)
    job_repo = JobRepository(session)
    match_repo = MatchResultRepository(session)
    app_repo = ApplicationRepository(session)
    ai_client = AIClient(settings)
    matcher = JobMatcher(
        ai_client, settings.matching.thinking_effort, settings.discovery
    )
    resume_tailor = ResumeTailor(ai_client, settings)
    cover_letter_gen = CoverLetterGenerator(ai_client, settings)
    candidate_summary = build_candidate_summary(profile)
    alerts = AlertCollector(settings)

    prefetched, prefetch_errors = {}, {}
    try:
        # Jobs stored before a filter existed are re-checked each run. Search
        # Only and dry runs must not mutate stored review state (SKIPPED is
        # permanent), and a run only judges the platforms it was asked to run.
        read_only = discover_only or settings.agent.dry_run
        try:
            if not read_only:
                repair_duplicated_text(session, apply=True)
                refiltered = reapply_filters(
                    session,
                    profile,
                    settings.discovery,
                    profile_id=profile_id,
                    apply=True,
                    platforms=platforms_to_run,
                )
                if refiltered["skipped"]:
                    log.info("stale_jobs_refiltered", **refiltered)
        except Exception as e:
            session.rollback()
            log.warning("reapply_filters_failed", error=str(e))
        # Keyless sources load their feeds concurrently up front.
        if any(is_api_platform(p) for p in platforms_to_run):
            for p in platforms_to_run:
                if is_api_platform(p):
                    emit(p, "loading feed")
            prefetched, prefetch_errors = prefetch_api_sources(
                settings, platforms_to_run
            )
        # Work list: one sweep over the platforms, then (appended below) a
        # catch-up sweep for platforms that ran out of their budget share
        # while other platforms left budget unused.
        work: list[tuple[str, int, bool]] = [
            (p, len(platforms_to_run) - i, False)
            for i, p in enumerate(platforms_to_run)
        ]
        quota_hit: list[str] = []
        first_sweep = len(work)
        work_idx = 0
        extended = False
        while True:
            if work_idx == first_sweep and not extended:
                extended = True
                if quota_hit and budget.remaining > 0:
                    # Budget left over while some platforms were capped: score
                    # their unscored jobs with it instead of leaving it idle.
                    work.extend(
                        (p, len(quota_hit) - i, True) for i, p in enumerate(quota_hit)
                    )
            if work_idx >= len(work):
                break
            plat, plats_left, catchup = work[work_idx]
            work_idx += 1
            if plat in prefetch_errors and not catchup:
                msg = f"{plat}: feed unavailable ({prefetch_errors[plat]})"
                warnings.append(msg)
                stats["notes"].append(msg)
                emit(plat, f"skipped ({prefetch_errors[plat]})")
                _mark_failed(plat)
                continue
            emit(plat, "starting browser")
            with ExitStack() as stack:
                bind_contextvars(platform=plat)
                try:
                    browser = stack.enter_context(_open_browser(plat, settings))
                except Exception as exc:
                    # E.g. a CDP Chrome that is not running: skip this platform
                    # instead of aborting the whole run.
                    reason = _failure_reason(exc)
                    msg = f"{plat}: browser unavailable ({reason})"
                    log.warning("platform_browser_failed", platform=plat, error=reason)
                    warnings.append(msg)
                    stats["notes"].append(msg)
                    emit(plat, "skipped (browser unavailable)")
                    _mark_failed(plat)
                    continue
                notice = getattr(browser, "fallback_notice", "")
                if notice and notice not in warnings:
                    warnings.append(notice)
                    emit(plat, "starting browser")
                driver = prefetched.pop(plat, None) or get_platform_driver(
                    plat, settings, browser
                )
                stack.callback(driver.close)

                emit(plat, "logging in")
                try:
                    logged_in = _login_driver(driver, plat, session, ai_client, profile)
                except Exception as exc:
                    # One platform's login failure must not abort the others.
                    session.rollback()  # a failed credential query must not poison later platforms
                    reason = _failure_reason(exc)
                    msg = f"{plat}: login failed ({reason})"
                    log.warning("platform_login_failed", platform=plat, error=reason)
                    warnings.append(msg)
                    stats["notes"].append(msg)
                    emit(plat, "skipped (login failed)")
                    _mark_failed(plat)
                    continue
                if not logged_in:
                    emit(plat, "skipped (no credentials)")
                    continue

                # Discover postings
                if not catchup:
                    searched.add(plat)
                emit(
                    plat,
                    "catching up on unscored jobs" if catchup else "searching for jobs",
                )
                # This platform's slice of the shared per-run AI budget.
                match_cap = budget.share(plats_left)
                postings_with_flags = _discover_postings(
                    driver,
                    # Catch-up: stored unscored jobs only, no fresh search.
                    {"keywords": [], "locations": [""]} if catchup else search,
                    job_repo,
                    platform=Platform(plat),
                    db_retry_limit=match_cap,
                    discovery=settings.discovery,
                    seen_keys=seen_keys,
                    counters=dup_counters,
                    profile_id=profile_id,
                )
                stats["duplicates"] = dup_counters.get("duplicates", 0)
                total_found = len(postings_with_flags)
                for msg in getattr(driver, "source_warnings", None) or []:
                    if msg not in stats["notes"]:
                        warnings.append(msg)
                        stats["notes"].append(msg)
                summary_fn = getattr(driver, "discovery_summary", None)
                if total_found == 0 and callable(summary_fn):
                    why = summary_fn()
                    if why and "outside the location filter" in why:
                        # Not a bug: preferences excluded everything. Say so.
                        locs = ", ".join(x for x in search.get("locations", []) if x)
                        msg = f"{plat}: 0 matched ({why}; locations: {locs or 'any'})"
                        log.info("discovery_zero_after_filters", platform=plat, why=why)
                        warnings.append(msg)
                        stats["notes"].append(msg)
                emit(plat, f"found {total_found} new")
                done_count = 0

                match_attempts_run = 0
                ai_calls_start = ai_client.call_count

                for posting, needs_detail in postings_with_flags:
                    if needs_detail:
                        try:
                            detailed = driver.get_job_details(posting.url)
                            posting.description = detailed.description
                        except Exception as e:
                            log.warning(
                                "detail_fetch_failed",
                                url=posting.url,
                                error=str(e),
                            )

                    job = job_repo.get_by_external_id(
                        posting.external_id, posting.platform
                    )
                    if job is not None:
                        # Another run may have scored/claimed this job since
                        # discovery; re-read and skip if no longer pending.
                        session.refresh(job)
                        if (
                            job.match_result is not None
                            or job.status != JobStatus.DISCOVERED
                        ):
                            continue
                    if job is None:
                        job = job_repo.create(
                            external_id=posting.external_id,
                            platform=posting.platform,
                            title=posting.title,
                            company=posting.company,
                            location=posting.location,
                            description=posting.description,
                            url=posting.url,
                            salary=posting.salary
                            or extract_salary(posting.description),
                            easy_apply=posting.easy_apply,
                            remote=posting.remote,
                            # Search Only and dry runs never take ownership.
                            profile_name="" if read_only else profile_id,
                            **_job_extras(posting),
                        )
                    else:
                        if posting.description and not job.description:
                            job.description = posting.description
                        elif not posting.description and job.description:
                            posting.description = job.description
                        if getattr(job, "dedupe_key", "") is None:
                            job.dedupe_key = _job_extras(posting)["dedupe_key"]
                        # Only a real run (which reviews the job) takes
                        # ownership, never Search Only or a dry run.
                        owner = job.profile_name or ""
                        if owner.strip() and owner != profile_id:
                            # Another profile's row: left alone (never decided or
                            # skipped by this run), like reapply_filters does.
                            continue
                        if not _claim_blank_owner(
                            job, profile_id, read_only=read_only, session=session
                        ):
                            continue  # another profile claimed it first
                    stats["discovered"] += 1
                    bind_contextvars(job_id=job.id)

                    # Cheap rules first: seniority/region, then exclusions,
                    # title and skill checks. No AI call or budget is spent.
                    skip = prefilter_posting(posting, profile, settings.discovery)
                    reason = skip.reason if skip else ""
                    if skip is None:
                        pre = matcher.prefilter(posting, profile)
                        reason = pre.reasoning if pre else ""
                    if reason:
                        skip_job(job, reason)
                        stats["skipped"] += 1
                        session.commit()
                        continue

                    # An identical job (same prompt hash) is never rescored.
                    score = cached_match(
                        job=job,
                        posting=posting,
                        matcher=matcher,
                        match_repo=match_repo,
                        profile=profile,
                    )
                    if score is not None:
                        stats["matched"] += 1
                        stats["cache_hits"] = stats.get("cache_hits", 0) + 1
                    else:
                        # Check if AI match budget is exhausted
                        # Failed match attempts never bump call_count; other AI calls
                        # (resume, cover letter) do, so budget on whichever is larger.
                        ai_used = max(
                            match_attempts_run, ai_client.call_count - ai_calls_start
                        )
                        if ai_used >= match_cap:
                            log.info(
                                "match_quota_reached",
                                limit=match_cap,
                                remaining_jobs=len(postings_with_flags)
                                - stats["discovered"],
                            )
                            job.status = JobStatus.DISCOVERED
                            session.commit()
                            if plat not in quota_hit and not catchup:
                                quota_hit.append(plat)
                            continue

                        # Match (failed attempts count toward the cap)
                        match_attempts_run += 1
                        stats["ai_attempts"] += 1
                        score = match_job(
                            job=job,
                            posting=posting,
                            matcher=matcher,
                            match_repo=match_repo,
                            profile=profile,
                        )
                        if score.error:
                            # Leave unscored/DISCOVERED; retried later with backoff.
                            stats["errors"] += 1
                            job.match_attempts = (job.match_attempts or 0) + 1
                            job.last_match_attempt_at = datetime.now(
                                timezone.utc
                            ).replace(tzinfo=None)
                            session.commit()
                            budget.fail_streak += 1
                            if budget.fail_streak >= 3:
                                log.error(
                                    "match_circuit_breaker_open",
                                    failures=budget.fail_streak,
                                )
                                stats["circuit_breaker_trips"] += 1
                                budget.tripped = True
                                warnings.append(
                                    f"{plat}: AI circuit breaker tripped "
                                    f"({budget.fail_streak} consecutive failures)"
                                )
                                break
                            continue
                        stats["matched"] += 1
                        budget.fail_streak = 0

                    # Decide
                    pending: tuple[str, str] | None = None
                    decision = decide_job(job, score, settings)
                    if decision == "auto_apply" and (
                        discover_only or is_api_platform(plat)
                    ):
                        # API sources cannot auto-apply; send to manual review.
                        decision = "queue"
                        job.status = JobStatus.QUEUED

                    if decision == "auto_apply" and apply_state.effective_owner(
                        job
                    ) not in ("", profile_id):
                        # Another profile's pending job: never auto-submit it
                        # (the attempt could not be claimed); leave it for review.
                        decision = "queue"
                        job.status = JobStatus.QUEUED

                    matched_skills: list[str] = []
                    if decision == "auto_apply" and not settings.agent.dry_run:
                        # Persist the new job, its match and the decision first:
                        # the rollback below must not discard them.
                        session.commit()
                        try:
                            matched_skills = get_matched_skills_for_job(job)
                        except Exception as e:
                            session.rollback()
                            # Fallible preparation happens before any claim; a
                            # job that cannot be prepared goes to review.
                            log.error(
                                "auto_apply_prepare_failed", job_id=job.id, error=str(e)
                            )
                            # Conditional: only the still-current auto decision
                            # is queued; a reviewer's change in the meantime
                            # (a Skip, a re-approval) is preserved.
                            queued_ok = job_repo.transition_status(
                                job.id,
                                JobStatus.QUEUED,
                                frozenset({JobStatus.AUTO_APPROVED}),
                                require_no_attempt=True,
                            )
                            session.commit()
                            if queued_ok:
                                session.refresh(job)
                                decision = "queue"
                            else:
                                decision = "skip"

                    if decision == "auto_apply":
                        if not settings.agent.dry_run:
                            # Persist the decision, then submit under an apply
                            # attempt like every other path (db.apply_state).
                            session.commit()
                            attempt = _begin_attempt(
                                session,
                                job,
                                apply_state.effective_owner(job),
                                profile_id,
                                statuses=frozenset({JobStatus.AUTO_APPROVED}),
                            )
                            if attempt is None:
                                log.info("auto_apply_no_longer_current", job_id=job.id)
                                stats["skipped"] += 1
                                continue
                            try:
                                result = apply_to_job(
                                    job=job,
                                    posting=posting,
                                    driver=driver,
                                    resume_tailor=resume_tailor,
                                    cover_letter_gen=cover_letter_gen,
                                    session=session,
                                    attempt=attempt,
                                    candidate_summary=candidate_summary,
                                    matched_skills=matched_skills,
                                    document_dir=settings.data_dir,
                                )
                                if result == "applied_late":
                                    pending = _late_submission(job, stats)
                                elif result == "superseded":
                                    stats["skipped"] += 1
                                else:
                                    pending = (
                                        "auto_applied"
                                        if result == "applied"
                                        else "failed",
                                        "",
                                    )
                                if result == "applied":
                                    stats["applied"] += 1
                                    _draft_after_submit(
                                        job=job,
                                        ai_client=ai_client,
                                        settings=settings,
                                        profile=profile,
                                        session=session,
                                    )
                            except apply_state.OutcomeNotRecorded as e:
                                pending = _outcome_unsaved(e, stats)
                            except Exception as e:
                                log.error(
                                    "apply_error",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                    platform=plat,
                                    error=str(e),
                                )
                                pending = ("failed", type(e).__name__)
                        else:
                            stats["applied"] += 1  # dry run counts
                            # A hypothetical decision must not become claimable
                            # work: leave it for review, like Search Only does.
                            job.status = JobStatus.QUEUED
                    elif decision == "queue":
                        stats["queued"] += 1
                        pending = ("queued", "")
                    else:
                        stats["skipped"] += 1

                    session.commit()
                    if pending:
                        alerts.add_job(
                            pending[0], job, score=score.score, error=pending[1]
                        )
                    done_count += 1
                    emit(plat, f"matching {done_count}/{total_found}")

                # Charge what this platform really used against the shared budget.
                budget.charge(
                    max(match_attempts_run, ai_client.call_count - ai_calls_start)
                )
                emit(plat, f"done ({total_found} new)")

        # Process approved jobs from the review queue (skip in discover-only mode)
        if discover_only:
            log.info("discover_only_skipping_apply_queue")
        else:
            # Only what this run was asked for: its platforms (minus any whose
            # discovery failed) and this profile's jobs. Approval authorizes a
            # job, not a run for a different platform or profile.
            queue_plats = [
                Platform(p)
                for p in platforms_to_run
                if p not in failed and not is_api_platform(p)
            ]
            # Kept deliberately: a platform whose discovery just failed (login
            # or session trouble) does not get its apply stage in the same run.
            # Its approvals are left for the next Run or Apply Approved, and
            # the run says so.
            held_plats = [
                Platform(p)
                for p in platforms_to_run
                if p in failed and not is_api_platform(p)
            ]
            if held_plats:
                held = job_repo.count_claimable_by_platform(held_plats, profile_id)
                for plat_obj, n in held.items():
                    msg = (
                        f"{plat_obj.value}: {n} approved job"
                        f"{'s' if n != 1 else ''} not applied because discovery "
                        "failed this run; left for the next Run or Apply Approved"
                    )
                    warnings.append(msg)
                    stats["notes"].append(msg)
            approved_jobs = (
                job_repo.list_by_status(
                    JobStatus.APPROVED,
                    statuses=apply_state.CLAIMABLE,
                    exclude_platforms=_API_PLATFORM_ENUMS,
                    platforms=queue_plats,
                    profile_name=profile_id,
                )
                if queue_plats
                else []
            )
            if approved_jobs:
                approved_plats = {j.platform.value for j in approved_jobs}
                for plat_name in approved_plats & set(plat_status):
                    emit(plat_name, "applying approved jobs")
                queue_errors = _process_approved_queue(
                    approved_jobs=approved_jobs,
                    settings=settings,
                    session=session,
                    app_repo=app_repo,
                    ai_client=ai_client,
                    resume_tailor=resume_tailor,
                    cover_letter_gen=cover_letter_gen,
                    candidate_summary=candidate_summary,
                    profile=profile,
                    stats=stats,
                    alerts=alerts,
                    profile_id=profile_id,
                )
                for plat_name in approved_plats & set(plat_status):
                    err = queue_errors.get(plat_name)
                    if err:
                        msg = f"{plat_name}: approved jobs not applied ({err})"
                        warnings.append(msg)
                        stats["notes"].append(msg)
                        emit(plat_name, f"done (approved jobs not applied: {err})")
                    else:
                        emit(plat_name, "done")

        for prov, reason in (getattr(ai_client, "unavailable", None) or {}).items():
            stats["notes"].append(
                f"AI provider {prov} unavailable for this run ({reason})"
            )
        stats["searched_platforms"] = len(searched)
        status, message = run_outcome(stats)
        if status == "failed":
            alerts.add_run_failure(
                "No platforms searched"
                if stats["failed_platforms"] and not searched
                else "AI provider unavailable",
                message,
            )
        log.info("pipeline_complete", **stats)
        return stats

    except Exception as e:
        session.rollback()
        log.error("pipeline_failed", error=str(e))
        raise
    finally:
        for leftover in prefetched.values():
            leftover.close()
        # Alerts are sent after all commits; flush never raises.
        alerts.flush()
        session.close()


def _claim_blank_owner(
    job, profile_id: str, *, read_only: bool = False, session=None
) -> bool:
    """A retried job found unowned (e.g. from standalone search) joins this run.

    Never on a read-only run (Search Only, dry run): a standalone search must
    not hand a profile lasting control of a job nobody approved.
    """
    if (
        not read_only
        and profile_id
        and not (getattr(job, "profile_name", None) or "").strip()
    ):
        if session is None:
            job.profile_name = profile_id
            return True
        # Conditional on the owner still being blank in the database: a profile
        # that got there first keeps the job.
        claimed = session.execute(
            update(Job)
            .where(
                Job.id == job.id,
                or_(Job.profile_name == "", Job.profile_name.is_(None)),
            )
            .values(profile_name=profile_id)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount:
            job.profile_name = profile_id  # keep the loaded object in step
        else:
            session.refresh(job)  # lost the race: show the real owner
            return False
    return True


def apply_approved(settings: Settings, profile_path: str = "") -> dict:
    """Apply to all APPROVED jobs from the review queue (skips discovery).

    Recorded on the Runs page like a pipeline run (kind ``apply_approved``).
    """
    run_id = _start_run_record(settings, RUN_KIND_APPLY_APPROVED, profile_path)
    try:
        stats = _apply_approved(settings, profile_path)
    except BaseException as e:
        _finish_run_record(
            settings, run_id, RunStatus.FAILED, error_message=str(e) or type(e).__name__
        )
        raise
    status, message = apply_approved_outcome(stats)
    _finish_run_record(
        settings,
        run_id,
        status,
        error_message=message,
        jobs_applied=stats["applied"],
        jobs_skipped=stats["skipped"],
    )
    return stats


def apply_approved_outcome(stats: dict) -> tuple[RunStatus, str]:
    """Run status and message for a finished Apply Approved."""
    notes = [n for n in (stats.get("notes") or []) if n]
    failed = int(stats.get("failed", 0))
    detail = "".join(f"; {n}" for n in [*(stats.get("failures") or [])[:5], *notes])
    if failed:
        plural = "application" if failed == 1 else "applications"
        if not stats.get("applied"):
            return RunStatus.FAILED, f"{failed} {plural} failed{detail}"
        return RunStatus.COMPLETED, f"Completed with {failed} failed {plural}{detail}"
    if notes:
        plural = "warning" if len(notes) == 1 else "warnings"
        return RunStatus.COMPLETED, f"Completed with {len(notes)} {plural}{detail}"
    return RunStatus.COMPLETED, ""


def _start_run_record(settings: Settings, kind: str, profile_path: str) -> int | None:
    """Add a RUNNING row to the run history; never fails the caller."""
    session = get_session(settings)
    try:
        run = AgentRunRepository(session).create(
            profile_name=profile_path,
            platform="all",
            kind=kind,
            dry_run=bool(settings.agent.dry_run),
        )
        session.commit()
        return run.id
    except Exception as e:
        session.rollback()
        log.warning("run_record_start_failed", kind=kind, error=str(e))
        return None
    finally:
        session.close()


def _finish_run_record(
    settings: Settings, run_id: int | None, status: RunStatus, **fields
) -> None:
    if run_id is None:
        return
    session = get_session(settings)
    try:
        AgentRunRepository(session).finish(run_id, status, **fields)
        session.commit()
    except Exception as e:
        session.rollback()
        log.warning("run_record_finish_failed", run_id=run_id, error=str(e))
    finally:
        session.close()


def _apply_approved(settings: Settings, profile_path: str = "") -> dict:
    stats: dict = {
        "applied": 0,
        "failed": 0,
        "skipped": 0,
        "adopted": 0,
        "other_profiles": 0,
        "not_tried": 0,
        "dry_run": bool(settings.agent.dry_run),
        "notes": [],
        "failures": [],  # "title at company: reason", shown with the run
    }

    session = get_session(settings)
    job_repo = JobRepository(session)
    ai_client = AIClient(settings)
    resume_tailor = ResumeTailor(ai_client, settings)
    cover_letter_gen = CoverLetterGenerator(ai_client, settings)
    profile = load_profile(profile_path) if profile_path else {}
    candidate_summary = build_candidate_summary(profile)
    alerts = AlertCollector(settings)

    try:
        # With a profile, scope in SQL (before the page limit) to its own rows
        # plus unowned (blank) ones. A row owned by any other value is left
        # alone and only counted: that owner may be a CLI profile outside the
        # dashboard's profile directory, so it cannot be told from an orphan.
        # Blank rows are claimed per job, only once the platform login has
        # succeeded and in the same transaction as the apply attempt.
        pid = profile_id_from_path(profile_path) if profile_path else ""
        if not settings.agent.dry_run:
            apply_state.release_expired(session)  # lapsed attempts of crashed workers
        # Without a profile there is no candidate context, so only explicit
        # approvals are drained (as before). An auto-approved job belongs to
        # the profile that decided it and needs that profile to submit.
        approved_jobs = job_repo.list_by_status(
            JobStatus.APPROVED,
            statuses=apply_state.CLAIMABLE if pid else frozenset({JobStatus.APPROVED}),
            exclude_platforms=_API_PLATFORM_ENUMS,
            limit=10_000,
            claimable_by=pid or None,
        )
        if not pid:
            stats["other_profiles"] = job_repo.count_by_statuses(
                frozenset({JobStatus.AUTO_APPROVED}), _API_PLATFORM_ENUMS
            )
            if stats["other_profiles"]:
                log.warning(
                    "auto_approved_jobs_need_a_profile",
                    count=stats["other_profiles"],
                    hint="run the pipeline with that profile (job-agent run --once -p <profile>) or use the dashboard",
                )
        loaded = _selected(approved_jobs)
        if pid:
            stats["other_profiles"] = job_repo.count_approved_owned_by_others(
                pid, _API_PLATFORM_ENUMS
            )
            if stats["other_profiles"]:
                log.info(
                    "approved_jobs_owned_by_other_profiles",
                    count=stats["other_profiles"],
                    profile=pid,
                )
        if not approved_jobs:
            log.info("no_approved_jobs")
            return stats

        log.info("applying_approved_jobs", count=len(approved_jobs))

        # Group by platform
        by_platform: dict[str, list] = {}
        for job in approved_jobs:
            by_platform.setdefault(job.platform.value, []).append(job)

        for plat, jobs in by_platform.items():
            bind_contextvars(platform=plat)
            if is_api_platform(plat):
                log.info("api_source_manual_apply_skipped", count=len(jobs))
                stats["skipped"] += len(jobs)
                continue
            cred = CredentialRepository(session).get(Platform(plat))
            name = _PLATFORM_LABELS.get(plat, plat.title())
            if not cred:
                log.warning("no_credentials_for_approved", platform=plat)
                stats["not_tried"] += len(jobs)
                stats["notes"].append(
                    f"{_jobs_phrase(len(jobs))} on {name} not tried: no saved "
                    f"login for {name} (add one in Settings)"
                )
                continue

            started = 0
            tally = -1  # applied+failed+skipped when the current job started
            try:
                with _open_browser(plat, settings) as browser:
                    driver = get_platform_driver(plat, settings, browser)
                    driver.login(cred.username, decrypt(cred.encrypted_password))

                    if profile and hasattr(driver, "set_ai_context"):
                        driver.set_ai_context(ai_client, profile)

                    for job in jobs:
                        started += 1
                        tally = _tally(stats)
                        bind_contextvars(job_id=job.id)
                        pending: tuple[str, str] | None = None
                        if settings.agent.dry_run:
                            # A dry run never claims, owns or records anything.
                            log.info("dry_run_approved", title=job.title)
                            stats["applied"] += 1
                            continue
                        # Re-read the approval right before submitting: the
                        # selection (and a slow login) may be stale after an
                        # Undo, Skip or re-approval under another profile. The
                        # claim also adopts a blank owner, atomically, and
                        # commits at once (no write transaction is held across
                        # the slow submit).
                        owner = loaded[job.id]
                        try:
                            posting, matched_skills = _prepare_submission(job)
                        except Exception as e:
                            session.rollback()  # a failed read must not poison the next claim
                            # Nothing was claimed: the job stays approved.
                            log.error(
                                "approved_job_prepare_failed",
                                job_id=job.id,
                                error=str(e),
                            )
                            stats["failed"] += 1
                            alerts.add_job("failed", job, error=type(e).__name__)
                            _note_failure(stats, job, type(e).__name__)
                            continue
                        attempt = _begin_attempt(session, job, owner, pid or owner)
                        if attempt is None:
                            log.info("approved_job_no_longer_current")
                            stats["skipped"] += 1
                            continue
                        if attempt.adopted:
                            stats["adopted"] += 1
                            log.info("approved_job_adopted", job_id=job.id, profile=pid)
                        try:
                            result = apply_to_job(
                                job=job,
                                posting=posting,
                                driver=driver,
                                resume_tailor=resume_tailor,
                                cover_letter_gen=cover_letter_gen,
                                session=session,
                                attempt=attempt,
                                candidate_summary=candidate_summary,
                                matched_skills=matched_skills,
                                document_dir=settings.data_dir,
                            )
                            if result == "applied_late":
                                pending = _late_submission(job, stats)
                                if attempt.adopted:
                                    # the reviewer's action handed the owner back
                                    stats["adopted"] -= 1
                            elif result == "superseded":
                                log.info("approved_job_superseded", job_id=job.id)
                                stats["skipped"] += 1
                                if attempt.adopted:
                                    stats["adopted"] -= 1
                            elif result == "applied":
                                pending = ("auto_applied", "")
                                stats["applied"] += 1
                                log.info(
                                    "approved_job_applied",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                )
                                _draft_after_submit(
                                    job=job,
                                    ai_client=ai_client,
                                    settings=settings,
                                    profile=profile,
                                    session=session,
                                )
                            else:
                                pending = ("failed", _recorded_failure(session, job))
                                stats["failed"] += 1
                                if attempt.adopted:
                                    stats["adopted"] -= 1
                                log.warning(
                                    "approved_job_apply_failed",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                    platform=plat,
                                )
                        except apply_state.OutcomeNotRecorded as e:
                            pending = _outcome_unsaved(e, stats)
                        except Exception as e:
                            # apply_to_job already resolved the attempt (a
                            # failure restores an owner this attempt adopted).
                            log.error(
                                "approved_job_error",
                                job_id=job.id,
                                title=job.title,
                                company=job.company,
                                platform=plat,
                                error=str(e),
                            )
                            pending = ("failed", type(e).__name__)
                            stats["failed"] += 1
                            if attempt.adopted:
                                stats["adopted"] -= 1

                        session.commit()
                        if pending:
                            alerts.add_job(pending[0], job, error=pending[1])
                            if pending[0] == "failed":
                                _note_failure(stats, job, pending[1])

                    driver.close()
            except Exception as e:
                session.rollback()  # a failed statement must not poison the next platform
                log.error("approved_platform_error", platform=plat, error=str(e))
                left = len(jobs) - started
                if started and _tally(stats) == tally:
                    left += (
                        1  # the job in progress was never counted (e.g. claim failed)
                    )
                stats["not_tried"] += left
                reason = _failure_reason(e)
                stats["notes"].append(
                    f"{name} stopped: {reason}"
                    + (f" ({_jobs_phrase(left)} not tried)" if left else "")
                )

        log.info("apply_approved_complete", **stats)
        return stats

    except Exception as e:
        session.rollback()
        log.error("apply_approved_failed", error=str(e))
        raise
    finally:
        alerts.flush()
        session.close()
