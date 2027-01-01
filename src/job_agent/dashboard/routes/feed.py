"""Review-first jobs feed: ranked list, filters, one-click actions, detail panel."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, current_app, make_response, render_template, request
from markupsafe import Markup
from sqlalchemy import and_, case, func, or_, select

from job_agent.dashboard.routes.actions import (
    _get_profiles,
    default_profile_name,
    profiles_dir_display,
)
from job_agent.config import profile_id_from_path
from job_agent.dashboard.documents import find_resume_pdf
from job_agent.db import apply_state
from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
from job_agent.db.repository import ApplicationRepository, JobRepository
from job_agent.db.session import get_session
from job_agent.platforms.api.base import is_api_platform
from job_agent.utils.json_helpers import parse_json_list
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("feed", __name__)

PER_PAGE = 30

# Friendly status groups shown in the filter bar.
STATUS_GROUPS: dict[str, list[JobStatus]] = {
    # Decision-ready: scored (or queued) jobs only. Discovered-but-unscored
    # jobs live under "unscored" so the default feed is not padded with them.
    "review": [JobStatus.MATCHED, JobStatus.QUEUED],
    "new": [JobStatus.MATCHED],
    "unscored": [JobStatus.DISCOVERED],
    "queued": [JobStatus.QUEUED, JobStatus.APPROVED, JobStatus.AUTO_APPROVED],
    "applied": [JobStatus.APPLIED],
    "skipped": [JobStatus.SKIPPED, JobStatus.REJECTED],
    "all": [],
}
STATUS_LABELS = {
    "review": "To review",
    "new": "New",
    "unscored": "Not scored",
    "queued": "Queued",
    "applied": "Applied",
    "skipped": "Skipped",
    "all": "All",
}
# Only these states may transition to APPROVED via the feed; never downgrade
# APPLIED (or in-flight/finished states) from a stale request.
APPLY_FROM_STATUSES = frozenset(
    {JobStatus.DISCOVERED, JobStatus.MATCHED, JobStatus.QUEUED}
)
# Skip is only valid for not-yet-applied jobs; never touch APPLIED/terminal states.
SKIP_FROM_STATUSES = frozenset(
    {
        JobStatus.DISCOVERED,
        JobStatus.MATCHED,
        JobStatus.QUEUED,
        JobStatus.AUTO_APPROVED,
        JobStatus.APPROVED,
    }
)
# API-source jobs have no automated applicator: while they sit in one of these
# states the user applies by hand ("Mark applied" / "Not applying").
MANUAL_PENDING_STATUSES = frozenset(
    {JobStatus.QUEUED, JobStatus.APPROVED, JobStatus.AUTO_APPROVED}
)
MARK_APPLIED_FROM_STATUSES = frozenset(
    {JobStatus.DISCOVERED, JobStatus.MATCHED} | MANUAL_PENDING_STATUSES
)
SORTS = {
    "score": "Best match",
    "newest": "Newest",
    "company": "Company A-Z",
}


def api_platforms() -> list[Platform]:
    """Platforms fed by public APIs (no browser applicator)."""
    return [p for p in Platform if is_api_platform(p.value)]


class _OwnerChanged(Exception):
    """The job got a different owner than the selected profile since it was read."""


class ProfileUnavailable(LookupError):
    """The profile file the request named is not (or no longer) available."""


def selected_profile_id(
    settings, requested: str | None = None, *, strict: bool = False
) -> str:
    """Profile id for ``requested`` (a profile file name), else the default's.

    The profile list is read once. A blank request means "the default". An
    explicitly named file that is missing falls back to the default only for
    read-only views; with ``strict`` (every write path) it raises instead, so a
    default is never substituted for an explicit request.
    """
    requested = requested or ""  # exact filename; strip() only decides "blank"
    profiles = _get_profiles()
    if requested.strip():
        if requested in profiles:
            return profile_id_from_path(requested)
        if strict:
            raise ProfileUnavailable(requested)
    name = default_profile_name(settings)
    return profile_id_from_path(name) if name else ""


def approved_apply_count(session, profile_id: str = "") -> int:
    """Approved jobs Apply Approved will actually submit.

    API jobs are skipped, and with a profile only its own and unowned jobs
    count: the worker never touches another profile's approvals, so neither
    does the number shown on the button.
    """
    # Without a profile the worker drains explicit approvals only.
    statuses = apply_state.CLAIMABLE if profile_id else frozenset({JobStatus.APPROVED})
    conds = [
        Job.status.in_(statuses),
        Job.platform.not_in(api_platforms()),
        # a recorded submission is never submitted again (the worker would only
        # reconcile it to applied), so it is not work on offer
        ~apply_state.has_submitted_application(),
        ~apply_state.live_attempt(),  # a worker mid-submit has it already
        ~apply_state.has_standing_warning(),  # needs a platform check first
    ]
    if profile_id:
        conds.append(apply_state.claimable_by(profile_id))
    return _count(session, *conds)


def queue_counts(session, profile_id: str = "") -> dict[str, int]:
    """Single source of truth for the queue numbers shown everywhere.

    ``queued``: jobs in the Queue (queued + approved + auto-approved), which is
    the nav badge, the Jobs strip, the Overview card and the Queue header.
    ``awaiting``: queued browser-platform jobs still needing a decision.
    ``manual``: API-source jobs to apply by hand. ``approved``: ready to submit.
    """
    api = api_platforms()
    queued_statuses = STATUS_GROUPS["queued"]
    return {
        "queued": _count(session, Job.status.in_(queued_statuses)),
        "awaiting": _count(
            session, Job.status == JobStatus.QUEUED, Job.platform.not_in(api)
        ),
        "manual": _count(
            session, Job.status.in_(queued_statuses), Job.platform.in_(api)
        ),
        "approved": approved_apply_count(session, profile_id),
    }


def platform_counts(session, status: str = "all") -> dict[str, int]:
    """Jobs per platform within the given status view (matches the list shown)."""
    stmt = select(Job.platform, func.count(Job.id))
    statuses = STATUS_GROUPS.get(status) or []
    if statuses:
        stmt = stmt.where(Job.status.in_(statuses))
    return {p.value: n for p, n in session.execute(stmt.group_by(Job.platform))}


def is_manual_job(job) -> bool:
    """API-source job awaiting a manual apply."""
    return is_api_platform(job.platform.value) and job.status in MANUAL_PENDING_STATUSES


def _valid_platform(value: str) -> bool:
    try:
        Platform(value)
    except ValueError:
        return False
    return True


def _filters_from_request() -> dict:
    platforms = [p for p in request.args.getlist("platform") if _valid_platform(p)]
    status = request.args.get("status", "review")
    if status not in STATUS_GROUPS:
        status = "review"
    sort = request.args.get("sort", "score")
    if sort not in SORTS:
        sort = "score"
    min_score = max(0, min(100, request.args.get("min_score", 0, type=int) or 0))
    return {
        "q": (request.args.get("q") or "").strip(),
        "platforms": platforms,
        "status": status,
        "sort": sort,
        "min_score": min_score,
        "bookmarked": request.args.get("bookmarked") == "1",
    }


def _sort_key(job: Job, sort: str):
    """Value of the primary sort key for a job (mirrors the ORDER BY)."""
    if sort == "company":
        return None  # computed by the DB (see _query_jobs) to match ORDER BY
    if sort == "newest":
        return 0
    match = job.match_result
    if match is None or match.score is None or _is_match_error(match):
        return -1.0
    return match.score


_UNSCORED_FLAGS = ("match_error", "parse_error")


def _is_match_error(match) -> bool:
    flags = match.red_flags or ""
    return any(f in flags for f in _UNSCORED_FLAGS)


def _effective_score():
    """Score as shown: legacy ``match_error``/``parse_error`` rows count as unscored (NULL)."""
    # instr() is a case-sensitive literal substring test (no LIKE wildcards),
    # matching ``_is_match_error``.
    flagged = or_(
        *(
            func.instr(func.coalesce(MatchResult.red_flags, ""), f) > 0
            for f in _UNSCORED_FLAGS
        )
    )
    return case((flagged, None), else_=MatchResult.score)


def _decode_cursor(raw: str | None):
    if not raw:
        return None
    try:
        key, dt, job_id = json.loads(raw)
        return key, datetime.fromisoformat(dt), int(job_id)
    except (ValueError, TypeError):
        return None


def _company_key():
    return func.lower(func.coalesce(Job.company, ""))


def _query_jobs(
    session, f: dict, after: str | None = None
) -> tuple[list[Job], str | None]:
    """Return one page of jobs plus a keyset cursor for the next page."""
    stmt = select(Job).outerjoin(MatchResult, MatchResult.job_id == Job.id)
    if f["q"]:
        like = f"%{f['q']}%"
        stmt = stmt.where(
            or_(
                Job.title.ilike(like),
                Job.company.ilike(like),
                Job.location.ilike(like),
            )
        )
    if f["platforms"]:
        stmt = stmt.where(Job.platform.in_([Platform(p) for p in f["platforms"]]))
    statuses = STATUS_GROUPS[f["status"]]
    if statuses:
        stmt = stmt.where(Job.status.in_(statuses))
    if f["min_score"]:
        stmt = stmt.where(_effective_score() >= f["min_score"] / 100)
    if f["bookmarked"]:
        stmt = stmt.where(Job.bookmarked.is_(True))

    cur = _decode_cursor(after)
    if f["sort"] == "newest":
        stmt = stmt.order_by(Job.discovered_at.desc(), Job.id.desc())
        if cur:
            _, cd, cid = cur
            stmt = stmt.where(
                or_(
                    Job.discovered_at < cd,
                    and_(Job.discovered_at == cd, Job.id < cid),
                )
            )
    elif f["sort"] == "company":
        key = _company_key()
        stmt = stmt.order_by(key, Job.discovered_at.desc(), Job.id.desc())
        if cur:
            ck, cd, cid = cur
            stmt = stmt.where(
                or_(
                    key > ck,
                    and_(key == ck, Job.discovered_at < cd),
                    and_(key == ck, Job.discovered_at == cd, Job.id < cid),
                )
            )
    else:
        key = func.coalesce(_effective_score(), -1.0)
        stmt = stmt.order_by(key.desc(), Job.discovered_at.desc(), Job.id.desc())
        if cur:
            ck, cd, cid = cur
            stmt = stmt.where(
                or_(
                    key < ck,
                    and_(key == ck, Job.discovered_at < cd),
                    and_(key == ck, Job.discovered_at == cd, Job.id < cid),
                )
            )
    jobs = list(session.scalars(stmt.limit(PER_PAGE + 1)).all())
    page_jobs = jobs[:PER_PAGE]
    next_cursor = None
    if len(jobs) > PER_PAGE and page_jobs:
        last = page_jobs[-1]
        cursor_key = None
        if f["sort"] == "company":
            # Use the DB's lower() so the cursor matches the ORDER BY exactly.
            cursor_key = session.scalar(select(_company_key()).where(Job.id == last.id))
        next_cursor = json.dumps(
            [
                cursor_key if f["sort"] == "company" else _sort_key(last, f["sort"]),
                last.discovered_at.isoformat(),
                last.id,
            ],
            separators=(",", ":"),
        )
    return page_jobs, next_cursor


def _count(session, *where) -> int:
    return session.scalar(select(func.count(Job.id)).where(*where)) or 0


def _stats(session) -> dict:
    today = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )
    total_apps = session.scalar(select(func.count(Application.id))) or 0
    confirmed = (
        session.scalar(
            select(func.count(Application.id)).where(
                Application.status == ApplicationStatus.CONFIRMED
            )
        )
        or 0
    )
    return {
        "new_today": _count(session, Job.discovered_at >= today),
        "queued": queue_counts(session)["queued"],
        "applied": _count(session, Job.status == JobStatus.APPLIED),
        "response_rate": round(confirmed / total_apps * 100) if total_apps else 0,
    }


def _timeago(dt: datetime | None) -> str:
    if not dt:
        return ""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    delta = now - dt.replace(tzinfo=None)
    secs = int(delta.total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if delta < timedelta(days=30):
        return f"{delta.days}d ago"
    if delta < timedelta(days=365):
        return f"{delta.days // 30}mo ago"
    return f"{delta.days // 365}y ago"


def _reltime(dt: datetime | None) -> Markup:
    """Relative time in a <time> element; the absolute date shows on hover."""
    if not dt:
        return Markup('<span class="muted">-</span>')
    absolute = dt.strftime("%b %d, %Y %H:%M") + " UTC"
    return Markup('<time datetime="{}" title="{}">{}</time>').format(
        dt.isoformat(), absolute, _timeago(dt)
    )


def _score_class(score: float | None) -> str:
    if score is None:
        return "none"
    if score >= 0.8:
        return "high"
    if score >= 0.6:
        return "mid"
    return "low"


PLATFORM_NAMES = {
    "linkedin": "LinkedIn",
    "indeed": "Indeed",
    "glassdoor": "Glassdoor",
    "ziprecruiter": "ZipRecruiter",
    "dice": "Dice",
    "wellfound": "Wellfound",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "remotive": "Remotive",
    "arbeitnow": "Arbeitnow",
    "remoteok": "RemoteOK",
    "weworkremotely": "We Work Remotely",
}


def _platform_name(platform) -> str:
    """Proper display name for a Platform enum or its string value."""
    value = getattr(platform, "value", platform)
    return PLATFORM_NAMES.get(str(value).lower(), str(value).title())


def _show_remote_tag(job) -> bool:
    """Show a Remote tag only if the location doesn't already say Remote."""
    if not job.remote:
        return False
    return "remote" not in (job.location or "").lower()


def unscored_count(session) -> int:
    """Jobs discovered but not scored yet (the "Not scored" view)."""
    return _count(session, Job.status.in_(STATUS_GROUPS["unscored"]))


@bp.record_once
def _register_helpers(state) -> None:
    state.app.jinja_env.filters["platform_name"] = _platform_name
    state.app.jinja_env.tests["show_remote_tag"] = _show_remote_tag
    state.app.jinja_env.filters["timeago"] = _timeago
    state.app.jinja_env.filters["reltime"] = _reltime
    state.app.jinja_env.filters["score_class"] = _score_class
    state.app.jinja_env.tests["api_job"] = lambda job: is_api_platform(
        job.platform.value
    )
    state.app.jinja_env.tests["manual_job"] = is_manual_job
    state.app.jinja_env.globals["apply_from"] = APPLY_FROM_STATUSES
    state.app.jinja_env.globals["skip_from"] = SKIP_FROM_STATUSES


@bp.route("/")
def index():
    """Ranked jobs feed (home)."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        f = _filters_from_request()
        after = request.args.get("after") or None
        jobs, next_cursor = _query_jobs(session, f, after)
        ctx = {
            "jobs": jobs,
            "next_cursor": next_cursor,
            "f": f,
            "platforms": list(Platform),
            "status_labels": STATUS_LABELS,
            "sorts": SORTS,
            "score_options": sorted({0, 60, 70, 80, 90, f["min_score"]}),
            "visible_statuses": [s.value for s in STATUS_GROUPS[f["status"]]],
            "platform_counts": platform_counts(session, f["status"]),
            "has_any_jobs": _count(session) > 0,
            "unscored_count": unscored_count(session),
        }
        target = request.headers.get("HX-Target")
        if request.headers.get("HX-Request") and target in (
            "feed-results",
            "feed-more",
        ):
            tpl = "feed/_items.html" if after else "feed/_results.html"
            ctx["oob_chips"] = not after
            return render_template(tpl, **ctx)
        ctx["stats"] = _stats(session)
        settings = current_app.config["SETTINGS"]
        ctx["approved_count"] = approved_apply_count(
            session, selected_profile_id(settings)
        )
        ctx["profiles"] = _get_profiles()
        ctx["profiles_dir"] = profiles_dir_display()
        ctx["default_profile"] = default_profile_name(current_app.config["SETTINGS"])
        return render_template("feed/index.html", **ctx)
    finally:
        session.close()


@bp.route("/feed/stats")
def stats():
    session = get_session(current_app.config["SETTINGS"])
    try:
        return render_template("feed/_stats.html", stats=_stats(session))
    finally:
        session.close()


@bp.route("/feed/nav-badge")
def nav_badge():
    """Sidebar Jobs badge; refreshed live when counts change."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        return render_template(
            "_nav_badge.html", nav_count=queue_counts(session)["queued"]
        )
    finally:
        session.close()


@bp.route("/feed/approved-action")
def approved_action():
    """Header 'Apply approved (N)' button; refreshed when stats change."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        settings = current_app.config["SETTINGS"]
        count = approved_apply_count(
            session, selected_profile_id(settings, request.args.get("profile"))
        )
        return render_template("feed/_apply_approved.html", approved_count=count)
    finally:
        session.close()


@bp.route("/feed/approved-count")
def approved_count_json():
    """Apply-approved count for a profile (the Overview selector's confirm text)."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        pid = selected_profile_id(
            current_app.config["SETTINGS"], request.args.get("profile")
        )
        return {"count": approved_apply_count(session, pid)}
    finally:
        session.close()


def _owner_serializer():
    from itsdangerous import URLSafeSerializer

    return URLSafeSerializer(current_app.secret_key or "", salt="undo-owner")


def _owner_marker(job_id: int, owner: str, token: str) -> str:
    return _owner_serializer().dumps({"job": job_id, "owner": owner, "token": token})


def _marker_owner(marker: str, job_id: int, token: str) -> str:
    """Owner an approval assigned, if ``marker`` is ours and bound to this undo."""
    from itsdangerous import BadSignature

    try:
        data = _owner_serializer().loads(marker)
    except BadSignature:
        return ""
    if data.get("job") != job_id or data.get("token") != token:
        return ""
    return str(data.get("owner") or "")


def _toast(
    resp,
    message: str,
    kind: str = "success",
    refresh_stats: bool = True,
    undo: dict | None = None,
):
    payload: dict = {"toast": {"message": message, "kind": kind}}
    if undo:
        payload["toast"]["undo"] = undo
    if refresh_stats:
        payload["feedstats"] = True
    resp.headers["HX-Trigger"] = json.dumps(payload)
    return resp


def _set_status(
    job_id: int,
    status: JobStatus,
    verb: str,
    allowed_from: frozenset[JobStatus] | None = None,
    on_success=None,
):
    session = get_session(current_app.config["SETTINGS"])
    try:
        repo = JobRepository(session)
        job = repo.get_by_id(job_id)
        if job is None:
            return _toast(make_response("", 404), "Job not found", "danger", False)
        previous = job.status
        if allowed_from is None:
            repo.update_status(job_id, status)
            ok = True
        else:
            # Atomic compare-and-set so we never race the apply worker.
            # Only from the status we just read, so the undo data stays accurate.
            ok = repo.transition_status(
                job_id, status, allowed_from & frozenset({previous})
            )
        if not ok:
            session.rollback()
            session.refresh(job)
            return _toast(
                make_response("", 409),
                f"No longer actionable ({job.status.value})",
                "warning",
            )
        extra: dict = {}
        if on_success is not None:
            extra = on_success(session, job) or {}
        owner_assigned = extra.pop("assigned_owner", "")
        owner_note = extra.pop("owner_note", "")
        # Capture this transition's own timestamp before committing, so a
        # later writer cannot leak its timestamp into the token.
        session.flush()
        session.refresh(job)
        token = job.updated_at.isoformat()
        if owner_assigned:
            # Server-signed, so Undo can tell this approval assigned the owner
            # (and never trusts a client-supplied owner).
            extra["clear_owner"] = _owner_marker(job_id, owner_assigned, token)
        session.commit()
        undo = None
        if allowed_from is not None and previous != status:
            undo = {
                "url": f"/feed/{job_id}/undo",
                "status": previous.value,
                "from": status.value,
                # Binds Undo to this exact transition: any later write (an
                # automatic refilter, a retried Undo) changes updated_at.
                "token": token,
                **extra,
            }
        return _toast(
            make_response("", 200),
            f"{verb}: {job.title} at {job.company}"
            + (
                f" (owned by {owner_note}: run Apply approved with that profile)"
                if owner_note
                else ""
            ),
            undo=undo,
        )
    except _OwnerChanged as changed:
        session.rollback()  # nothing was committed
        return _toast(
            make_response("", 409),
            f"Owned by {changed}: switch to that profile to approve it.",
            "warning",
            False,
        )
    except Exception as e:  # pragma: no cover - defensive
        session.rollback()
        log.warning("feed_action_failed", job_id=job_id, error=str(e))
        return _toast(make_response("", 500), "Action failed", "danger", False)
    finally:
        session.close()


@bp.route("/feed/<int:job_id>/apply", methods=["POST"])
def apply(job_id: int):
    """Approve a job; the apply step picks up approved jobs.

    API-source jobs have no automated applicator, so the UI opens the original
    posting for a manual apply and the job is kept as QUEUED (never APPROVED,
    which would strand it).
    """
    session = get_session(current_app.config["SETTINGS"])
    try:
        job = JobRepository(session).get_by_id(job_id)
        is_api = job is not None and is_api_platform(job.platform.value)
        existing_owner = (job.profile_name or "") if job is not None else ""
    finally:
        session.close()
    if is_api:
        return _set_status(
            job_id,
            JobStatus.QUEUED,
            "Opened for manual apply",
            APPLY_FROM_STATUSES,
        )

    # Resolved before the write session opens (it uses its own session). The
    # profile selected on the page (sent with the request) wins over the
    # default so Apply Approved, which submits the same selection, finds the
    # job under that profile.
    requested = request.form.get("profile") or ""
    try:
        active_id = selected_profile_id(
            current_app.config["SETTINGS"], requested, strict=True
        )
        if existing_owner.strip() and active_id and existing_owner != active_id:
            # Refused before anything is committed: approving it under another
            # profile would be run (or skipped) by that profile instead.
            return _toast(
                make_response("", 409),
                f"Owned by {existing_owner}: switch to that profile to approve it.",
                "warning",
                False,
            )
    except ProfileUnavailable:
        # Never fall back to another profile and persist ownership under it.
        return _toast(
            make_response("", 400),
            f"Profile {requested} is not available; reload the page.",
            "danger",
            False,
        )

    def _assign_owner(session, job):
        # A blank owner (e.g. from the standalone `search`) would never be
        # picked up by a profile's run; give it the active profile's id.
        session.refresh(job)  # the status UPDATE above holds the write lock
        if (
            active_id
            and (job.profile_name or "").strip()
            and job.profile_name != active_id
        ):
            # Another run assigned an owner after the first read: refuse, never
            # approve the job under a profile that does not own it.
            raise _OwnerChanged(job.profile_name)
        if active_id and not (job.profile_name or "").strip():
            job.profile_name = active_id
            # Undo hands the ownership back along with the status.
            return {"assigned_owner": active_id}
        if active_id and job.profile_name != active_id:
            # Approved, but it stays with its existing owner: say so.
            return {"owner_note": job.profile_name}
        return {}

    return _set_status(
        job_id,
        JobStatus.APPROVED,
        "Approved to apply",
        APPLY_FROM_STATUSES,
        on_success=_assign_owner,
    )


@bp.route("/feed/<int:job_id>/mark-applied", methods=["POST"])
def mark_applied(job_id: int):
    """Record a manual apply for an API-source job (with undo)."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job = JobRepository(session).get_by_id(job_id)
        if job is not None and not is_api_platform(job.platform.value):
            return _toast(
                make_response("", 400),
                "Only API-source jobs are applied manually",
                "danger",
                False,
            )
    finally:
        session.close()
    return _set_status(
        job_id,
        JobStatus.APPLIED,
        "Marked applied",
        MARK_APPLIED_FROM_STATUSES,
        on_success=_record_manual_application,
    )


MARKED_BY_HAND = "Marked applied by hand"


def _record_manual_application(session, job: Job) -> None:
    """Create the Application row a real apply would, so the job shows up on
    the Applications page. Idempotent: an existing record is left untouched."""
    app_repo = ApplicationRepository(session)
    existing = app_repo.get_by_job_id(job.id)
    if existing is None:
        app_repo.create(
            job_id=job.id,
            status=ApplicationStatus.SUBMITTED,
            applied_at=datetime.now(timezone.utc),
        )
    elif existing.status == ApplicationStatus.PENDING:
        # A reopened row (waiting for a retry) that was then applied by hand.
        earlier = existing.error_message or ""
        existing.status = ApplicationStatus.SUBMITTED
        existing.applied_at = datetime.now(timezone.utc)
        # Marked so Undo can tell a promoted row from a new manual record.
        existing.error_message = MARKED_BY_HAND + (
            f"; earlier: {earlier}" if earlier else ""
        )


def _is_manual_application(app) -> bool:
    # Manual records carry no generated artefacts or errors (API-source jobs
    # have no automated applicator, so a real apply never produces this shape).
    return (
        app.status == ApplicationStatus.SUBMITTED
        and not app.resume_path
        and not app.cover_letter_path
        and not app.screenshot_path
        and not app.error_message
    )


@bp.route("/feed/<int:job_id>/card")
def card(job_id: int):
    """One rendered job card (used to refresh a card in place after an action)."""
    status = request.args.get("status", "review")
    if status not in STATUS_GROUPS:
        status = "review"
    session = get_session(current_app.config["SETTINGS"])
    try:
        job = JobRepository(session).get_by_id(job_id)
        if job is None:
            return "", 404
        return render_template(
            "feed/_card.html",
            job=job,
            f={"status": status, "bookmarked": request.args.get("bookmarked") == "1"},
            visible_statuses=[s.value for s in STATUS_GROUPS[status]],
        )
    finally:
        session.close()


@bp.route("/feed/<int:job_id>/skip", methods=["POST"])
def skip(job_id: int):
    return _set_status(job_id, JobStatus.SKIPPED, "Skipped", SKIP_FROM_STATUSES)


# States an undo may restore to / from (the two feed actions and their sources).
UNDO_FROM_STATUSES = frozenset(
    {JobStatus.APPROVED, JobStatus.SKIPPED, JobStatus.QUEUED, JobStatus.APPLIED}
)


@bp.route("/feed/<int:job_id>/undo", methods=["POST"])
def undo(job_id: int):
    """Restore the status a job had before Apply/Skip.

    Uses the atomic compare-and-set helper so it only succeeds while the job is
    still in the state the action put it in, unchanged since that action (the
    token is the job's updated_at right after it), so a retried Undo or a later
    automatic change is never mistaken for the transition being undone.
    """
    try:
        previous = JobStatus(request.form.get("status", ""))
        current = JobStatus(request.form.get("from", ""))
        token = datetime.fromisoformat(request.form.get("token", ""))
    except ValueError:
        return _toast(make_response("", 400), "Cannot undo", "danger", False)
    if current not in UNDO_FROM_STATUSES or previous not in SKIP_FROM_STATUSES:
        return _toast(make_response("", 400), "Cannot undo", "danger", False)
    session = get_session(current_app.config["SETTINGS"])
    try:
        repo = JobRepository(session)
        if current == JobStatus.APPLIED:
            # Only a manual "Mark applied" may be undone; never a real application.
            job = repo.get_by_id(job_id)
            if job is None or not is_api_platform(job.platform.value):
                return _toast(make_response("", 400), "Cannot undo", "danger", False)
        ok = repo.transition_status(
            job_id, previous, frozenset({current}), expected_updated_at=token
        )
        if not ok:
            session.rollback()
            return _toast(make_response("", 409), "Can no longer be undone", "warning")
        marker = request.form.get("clear_owner") or ""
        owner = _marker_owner(marker, job_id, request.form.get("token", ""))
        if marker and not owner:
            # The approval assigned an owner but the marker no longer verifies
            # (e.g. the signing key changed after a restart): restoring only
            # the status would leave the owner behind, so refuse and say so.
            session.rollback()
            return _toast(
                make_response("", 409),
                "Undo is no longer available for this approval. "
                "Reload the page and try again.",
                "warning",
                False,
            )
        if owner and previous != JobStatus.APPROVED:
            # This very approval assigned the owner (blank before); hand it
            # back. The marker is signed and bound to the job and token.
            job = repo.get_by_id(job_id)
            if job is not None and job.profile_name == owner:
                job.profile_name = ""
        if current == JobStatus.APPLIED:
            app_repo = ApplicationRepository(session)
            app = app_repo.get_by_job_id(job_id)
            if app is not None and _is_manual_application(app):
                session.delete(app)
            elif (
                app is not None
                and app.status == ApplicationStatus.SUBMITTED
                and (app.error_message or "").startswith(
                    (
                        "Reopened after checking",
                        "Retried after checking",
                        MARKED_BY_HAND,
                    )
                )
            ):
                # Mark applied had promoted an existing row: put it back.
                app.status = ApplicationStatus.PENDING
                app.applied_at = None
                message = app.error_message or ""
                if message.startswith(MARKED_BY_HAND):
                    _, _, earlier = message.partition("; earlier: ")
                    app.error_message = earlier
        session.commit()
        return _toast(make_response("", 200), "Undone")
    except Exception as e:  # pragma: no cover - defensive
        session.rollback()
        log.warning("feed_undo_failed", job_id=job_id, error=str(e))
        return _toast(make_response("", 500), "Undo failed", "danger", False)
    finally:
        session.close()


@bp.route("/feed/<int:job_id>/save", methods=["POST"])
def save(job_id: int):
    session = get_session(current_app.config["SETTINGS"])
    try:
        job = JobRepository(session).toggle_bookmark(job_id)
        session.commit()
        if job is None:
            return "", 404
        resp = make_response(render_template("feed/_save_btn.html", job=job))
        return _toast(
            resp,
            "Saved" if job.bookmarked else "Removed from saved",
            refresh_stats=False,
        )
    finally:
        session.close()


@bp.route("/feed/<int:job_id>/panel")
def panel(job_id: int):
    """Detail drawer content for a job."""
    settings = current_app.config["SETTINGS"]
    session = get_session(settings)
    try:
        job = JobRepository(session).get_by_id(job_id)
        if job is None:
            return '<div class="empty-state"><p>Job not found</p></div>', 404
        match = job.match_result
        resume_dir = Path(settings.data_dir / "resumes")
        safe_name = f"{job.company}_{job.external_id}".replace(" ", "_")[:60]
        return render_template(
            "feed/_panel.html",
            job=job,
            match=match,
            matched_skills=parse_json_list(match.matched_skills) if match else [],
            missing_skills=parse_json_list(match.missing_skills) if match else [],
            red_flags=parse_json_list(match.red_flags) if match else [],
            has_resume_pdf=find_resume_pdf(settings, job) is not None,
            has_resume_md=(resume_dir / f"{safe_name}.md").exists(),
            application=job.application,
        )
    finally:
        session.close()
