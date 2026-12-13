"""Discovery → Dedup → Match → Decide → Apply pipeline."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from job_agent.ai.client import AIClient
from job_agent.ai.cover_letter import CoverLetterGenerator
from job_agent.ai.job_matcher import JobMatcher
from job_agent.ai.resume_tailor import ResumeTailor
from job_agent.browser.manager import BrowserManager
from job_agent.config import Settings, load_profile
from job_agent.db.models import (
    ApplicationStatus,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
from job_agent.db.repository import (
    ApplicationRepository,
    CredentialRepository,
    JobRepository,
    MatchResultRepository,
)
from job_agent.db.session import get_session
from job_agent.platforms.api.base import is_api_platform
from job_agent.orchestrator.pipeline_steps import (
    apply_to_job,
    build_candidate_summary,
    decide_job,
    generate_cold_email_draft,
    get_matched_skills_for_job,
    match_job,
)
from job_agent.notifications.service import AlertCollector
from job_agent.platforms.base import JobPosting, PlatformDriver
from job_agent.platforms.linkedin.driver import LinkedInDriver
from job_agent.utils.crypto import decrypt
from job_agent.utils.logging import bind_contextvars, get_logger

log = get_logger(__name__)


_API_PLATFORM_ENUMS = [p for p in Platform if is_api_platform(p.value)]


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


def _discover_postings(
    driver: PlatformDriver,
    search: dict,
    job_repo: JobRepository,
    platform: Platform | None = None,
    db_retry_limit: int = 0,
) -> list[tuple[JobPosting, bool]]:
    """Discover job postings for all keywords/locations. Returns list of (posting, needs_detail).

    When ``platform`` and ``db_retry_limit`` are given, unscored DISCOVERED jobs
    stored for that platform (e.g. reset by ``requeue-match-errors``) are also
    retried even if they no longer appear in the current search results.
    """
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
                    # Matching uses the posting, so restore the stored text.
                    if not posting.description and existing.description:
                        posting.description = existing.description
                    retries.append((existing.match_attempts or 0, posting))
                    seen_ids.add(key)
                    continue
                if new_this_query >= 25:
                    continue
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
) -> None:
    """Process all APPROVED jobs grouped by platform, each with its own browser."""
    if not approved_jobs:
        return

    log.info("processing_approved_jobs", count=len(approved_jobs))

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
                        log.info("dry_run_approved", title=job.title)
                        job.status = JobStatus.APPLIED
                        app_repo.create_or_update(job_id=job.id, resume_path="")
                        stats["applied"] += 1
                        session.commit()
                        continue

                    try:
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
                        matched_skills = get_matched_skills_for_job(job)
                        success = apply_to_job(
                            job=job,
                            posting=posting,
                            driver=driver,
                            resume_tailor=resume_tailor,
                            cover_letter_gen=cover_letter_gen,
                            app_repo=app_repo,
                            candidate_summary=candidate_summary,
                            matched_skills=matched_skills,
                        )
                        pending = ("auto_applied" if success else "failed", "")
                        if success:
                            stats["applied"] += 1
                            log.info(
                                "approved_job_applied",
                                job_id=job.id,
                                title=job.title,
                                company=job.company,
                            )
                            generate_cold_email_draft(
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
                    except Exception as e:
                        log.error(
                            "approved_job_error",
                            job_id=job.id,
                            title=job.title,
                            company=job.company,
                            platform=plat,
                            error=str(e),
                        )
                        job.status = JobStatus.APPLY_FAILED
                        pending = ("failed", type(e).__name__)
                        app_repo.create_or_update(
                            job_id=job.id,
                            resume_path="",
                            cover_letter_path="",
                            status=ApplicationStatus.FAILED,
                            error_message=str(e)[:500],
                        )

                    session.commit()
                    if alerts is not None and pending:
                        alerts.add_job(pending[0], job, error=pending[1])

                driver.close()
        except Exception as e:
            log.error("approved_platform_error", platform=plat, error=str(e))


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
                    duplicate_of = job_repo.find_cross_platform_duplicate(
                        posting.title, posting.company, posting.platform
                    )
                    job = job_repo.create(
                        external_id=posting.external_id,
                        platform=posting.platform,
                        title=posting.title,
                        company=posting.company,
                        location=posting.location,
                        description=posting.description,
                        url=posting.url,
                        salary=posting.salary,
                        easy_apply=posting.easy_apply,
                        remote=posting.remote,
                        duplicate_of_id=duplicate_of.id if duplicate_of else None,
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
    search = profile.get("search", {})
    stats = {
        "discovered": 0,
        "matched": 0,
        "applied": 0,
        "queued": 0,
        "skipped": 0,
        "errors": 0,
    }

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

    emit()

    session = get_session(settings)
    job_repo = JobRepository(session)
    match_repo = MatchResultRepository(session)
    app_repo = ApplicationRepository(session)
    ai_client = AIClient(settings)
    matcher = JobMatcher(ai_client, settings.matching.thinking_effort)
    resume_tailor = ResumeTailor(ai_client, settings)
    cover_letter_gen = CoverLetterGenerator(ai_client, settings)
    candidate_summary = build_candidate_summary(profile)
    alerts = AlertCollector(settings)

    try:
        for plat in platforms_to_run:
            emit(plat, "starting browser")
            with _open_browser(plat, settings) as browser, ExitStack() as stack:
                bind_contextvars(platform=plat)
                notice = getattr(browser, "fallback_notice", "")
                if notice and notice not in warnings:
                    warnings.append(notice)
                    emit(plat, "starting browser")
                driver = get_platform_driver(plat, settings, browser)
                stack.callback(driver.close)

                emit(plat, "logging in")
                if not _login_driver(driver, plat, session, ai_client, profile):
                    emit(plat, "skipped (no credentials)")
                    continue

                # Discover postings
                emit(plat, "searching for jobs")
                match_cap = settings.matching.max_ai_calls_per_run
                postings_with_flags = _discover_postings(
                    driver,
                    search,
                    job_repo,
                    platform=Platform(plat),
                    db_retry_limit=match_cap,
                )
                total_found = len(postings_with_flags)
                emit(plat, f"found {total_found} new")
                done_count = 0

                match_attempts_run = 0
                match_failures_run = 0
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
                            salary=posting.salary,
                            easy_apply=posting.easy_apply,
                            remote=posting.remote,
                            profile_name=profile.get("name", ""),
                        )
                    elif posting.description and not job.description:
                        job.description = posting.description
                    elif not posting.description and job.description:
                        posting.description = job.description
                    stats["discovered"] += 1
                    bind_contextvars(job_id=job.id)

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
                        continue

                    # Match (failed attempts count toward the cap)
                    match_attempts_run += 1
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
                        match_failures_run += 1
                        job.match_attempts = (job.match_attempts or 0) + 1
                        job.last_match_attempt_at = datetime.now(timezone.utc).replace(
                            tzinfo=None
                        )
                        session.commit()
                        if match_failures_run >= 3 and (
                            match_failures_run == match_attempts_run
                        ):
                            log.error(
                                "match_circuit_breaker_open",
                                failures=match_failures_run,
                            )
                            break
                        continue
                    stats["matched"] += 1

                    # Decide
                    pending: tuple[str, str] | None = None
                    decision = decide_job(job, score, settings)
                    if decision == "auto_apply" and (
                        discover_only or is_api_platform(plat)
                    ):
                        # API sources cannot auto-apply; send to manual review.
                        decision = "queue"
                        job.status = JobStatus.QUEUED

                    if decision == "auto_apply":
                        if not settings.agent.dry_run:
                            try:
                                matched_skills = get_matched_skills_for_job(job)
                                success = apply_to_job(
                                    job=job,
                                    posting=posting,
                                    driver=driver,
                                    resume_tailor=resume_tailor,
                                    cover_letter_gen=cover_letter_gen,
                                    app_repo=app_repo,
                                    candidate_summary=candidate_summary,
                                    matched_skills=matched_skills,
                                )
                                pending = (
                                    "auto_applied" if success else "failed",
                                    "",
                                )
                                if success:
                                    stats["applied"] += 1
                                    generate_cold_email_draft(
                                        job=job,
                                        ai_client=ai_client,
                                        settings=settings,
                                        profile=profile,
                                        session=session,
                                    )
                            except Exception as e:
                                log.error(
                                    "apply_error",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                    platform=plat,
                                    error=str(e),
                                )
                                job.status = JobStatus.APPLY_FAILED
                                pending = ("failed", type(e).__name__)
                                app_repo.create_or_update(
                                    job_id=job.id,
                                    resume_path="",
                                    cover_letter_path="",
                                    status=ApplicationStatus.FAILED,
                                    error_message=str(e)[:500],
                                )
                        else:
                            stats["applied"] += 1  # dry run counts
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

                emit(plat, f"done ({total_found} new)")

        # Process approved jobs from the review queue (skip in discover-only mode)
        if discover_only:
            log.info("discover_only_skipping_apply_queue")
        else:
            approved_jobs = job_repo.list_by_status(
                JobStatus.APPROVED, exclude_platforms=_API_PLATFORM_ENUMS
            )
            if approved_jobs:
                approved_plats = {j.platform.value for j in approved_jobs}
                for plat_name in approved_plats & set(plat_status):
                    emit(plat_name, "applying approved jobs")
                _process_approved_queue(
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
                )
                for plat_name in approved_plats & set(plat_status):
                    emit(plat_name, "done")

        log.info("pipeline_complete", **stats)
        return stats

    except Exception as e:
        session.rollback()
        log.error("pipeline_failed", error=str(e))
        raise
    finally:
        # Alerts are sent after all commits; flush never raises.
        alerts.flush()
        session.close()


def apply_approved(settings: Settings, profile_path: str = "") -> dict[str, int]:
    """Apply to all APPROVED jobs from the review queue (skips discovery)."""
    stats = {"applied": 0, "failed": 0, "skipped": 0}

    session = get_session(settings)
    job_repo = JobRepository(session)
    app_repo = ApplicationRepository(session)
    ai_client = AIClient(settings)
    resume_tailor = ResumeTailor(ai_client, settings)
    cover_letter_gen = CoverLetterGenerator(ai_client, settings)
    profile = load_profile(profile_path) if profile_path else {}
    candidate_summary = build_candidate_summary(profile)
    alerts = AlertCollector(settings)

    try:
        approved_jobs = job_repo.list_by_status(
            JobStatus.APPROVED, exclude_platforms=_API_PLATFORM_ENUMS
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
            if not cred:
                log.warning("no_credentials_for_approved", platform=plat)
                continue

            try:
                with _open_browser(plat, settings) as browser:
                    driver = get_platform_driver(plat, settings, browser)
                    driver.login(cred.username, decrypt(cred.encrypted_password))

                    if profile and hasattr(driver, "set_ai_context"):
                        driver.set_ai_context(ai_client, profile)

                    for job in jobs:
                        bind_contextvars(job_id=job.id)
                        pending: tuple[str, str] | None = None
                        try:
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
                            matched_skills = get_matched_skills_for_job(job)
                            success = apply_to_job(
                                job=job,
                                posting=posting,
                                driver=driver,
                                resume_tailor=resume_tailor,
                                cover_letter_gen=cover_letter_gen,
                                app_repo=app_repo,
                                candidate_summary=candidate_summary,
                                matched_skills=matched_skills,
                            )
                            pending = ("auto_applied" if success else "failed", "")
                            if success:
                                stats["applied"] += 1
                                log.info(
                                    "approved_job_applied",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                )
                                generate_cold_email_draft(
                                    job=job,
                                    ai_client=ai_client,
                                    settings=settings,
                                    profile=profile,
                                    session=session,
                                )
                            else:
                                stats["failed"] += 1
                                log.warning(
                                    "approved_job_apply_failed",
                                    job_id=job.id,
                                    title=job.title,
                                    company=job.company,
                                    platform=plat,
                                )
                        except Exception as e:
                            session.rollback()
                            log.error(
                                "approved_job_error",
                                job_id=job.id,
                                title=job.title,
                                company=job.company,
                                platform=plat,
                                error=str(e),
                            )
                            job.status = JobStatus.APPLY_FAILED
                            pending = ("failed", type(e).__name__)
                            stats["failed"] += 1

                        session.commit()
                        if pending:
                            alerts.add_job(pending[0], job, error=pending[1])

                    driver.close()
            except Exception as e:
                log.error("approved_platform_error", platform=plat, error=str(e))

        log.info("apply_approved_complete", **stats)
        return stats

    except Exception as e:
        session.rollback()
        log.error("apply_approved_failed", error=str(e))
        raise
    finally:
        alerts.flush()
        session.close()
