"""Review-first jobs feed: ranked list, filters, one-click actions, detail panel."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, current_app, make_response, render_template, request
from sqlalchemy import func, or_, select

from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
from job_agent.db.repository import JobRepository
from job_agent.db.session import get_session
from job_agent.utils.json_helpers import parse_json_list
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("feed", __name__)

PER_PAGE = 30

# Friendly status groups shown in the filter bar.
STATUS_GROUPS: dict[str, list[JobStatus]] = {
    "review": [JobStatus.DISCOVERED, JobStatus.MATCHED, JobStatus.QUEUED],
    "new": [JobStatus.DISCOVERED, JobStatus.MATCHED],
    "queued": [JobStatus.QUEUED, JobStatus.APPROVED, JobStatus.AUTO_APPROVED],
    "applied": [JobStatus.APPLIED],
    "skipped": [JobStatus.SKIPPED, JobStatus.REJECTED],
    "all": [],
}
STATUS_LABELS = {
    "review": "To review",
    "new": "New",
    "queued": "Queued",
    "applied": "Applied",
    "skipped": "Skipped",
    "all": "All",
}
SORTS = {
    "score": "Best match",
    "newest": "Newest",
    "company": "Company A-Z",
}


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


def _query_jobs(session, f: dict, page: int) -> tuple[list[Job], bool]:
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
        stmt = stmt.where(MatchResult.score >= f["min_score"] / 100)
    if f["bookmarked"]:
        stmt = stmt.where(Job.bookmarked.is_(True))

    if f["sort"] == "newest":
        stmt = stmt.order_by(Job.discovered_at.desc())
    elif f["sort"] == "company":
        stmt = stmt.order_by(func.lower(Job.company), Job.discovered_at.desc())
    else:
        stmt = stmt.order_by(
            MatchResult.score.is_(None),
            MatchResult.score.desc(),
            Job.discovered_at.desc(),
        )
    stmt = stmt.limit(PER_PAGE + 1).offset((page - 1) * PER_PAGE)
    jobs = list(session.scalars(stmt).all())
    return jobs[:PER_PAGE], len(jobs) > PER_PAGE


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
        "queued": _count(
            session, Job.status.in_([JobStatus.QUEUED, JobStatus.APPROVED])
        ),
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
    return dt.strftime("%b %d")


def _score_class(score: float | None) -> str:
    if score is None:
        return "none"
    if score >= 0.8:
        return "high"
    if score >= 0.6:
        return "mid"
    return "low"


@bp.record_once
def _register_helpers(state) -> None:
    state.app.jinja_env.filters["timeago"] = _timeago
    state.app.jinja_env.filters["score_class"] = _score_class


@bp.route("/")
def index():
    """Ranked jobs feed (home)."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        f = _filters_from_request()
        page = max(1, request.args.get("page", 1, type=int) or 1)
        jobs, has_more = _query_jobs(session, f, page)
        ctx = {
            "jobs": jobs,
            "has_more": has_more,
            "page": page,
            "f": f,
            "platforms": list(Platform),
            "status_labels": STATUS_LABELS,
            "sorts": SORTS,
        }
        target = request.headers.get("HX-Target")
        if request.headers.get("HX-Request") and target in (
            "feed-results",
            "feed-more",
        ):
            tpl = "feed/_items.html" if page > 1 else "feed/_results.html"
            return render_template(tpl, **ctx)
        ctx["stats"] = _stats(session)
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


def _toast(resp, message: str, kind: str = "success", refresh_stats: bool = True):
    payload: dict = {"toast": {"message": message, "kind": kind}}
    if refresh_stats:
        payload["feedstats"] = True
    resp.headers["HX-Trigger"] = json.dumps(payload)
    return resp


def _set_status(job_id: int, status: JobStatus, verb: str):
    session = get_session(current_app.config["SETTINGS"])
    try:
        job = JobRepository(session).update_status(job_id, status)
        session.commit()
        if job is None:
            return _toast(make_response("", 404), "Job not found", "danger", False)
        return _toast(make_response("", 200), f"{verb}: {job.title} at {job.company}")
    except Exception as e:  # pragma: no cover - defensive
        session.rollback()
        log.warning("feed_action_failed", job_id=job_id, error=str(e))
        return _toast(make_response("", 500), "Action failed", "danger", False)
    finally:
        session.close()


@bp.route("/feed/<int:job_id>/apply", methods=["POST"])
def apply(job_id: int):
    """Approve a job; the apply step picks up approved jobs."""
    return _set_status(job_id, JobStatus.APPROVED, "Approved to apply")


@bp.route("/feed/<int:job_id>/skip", methods=["POST"])
def skip(job_id: int):
    return _set_status(job_id, JobStatus.SKIPPED, "Skipped")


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
            has_resume_pdf=(resume_dir / f"{safe_name}.pdf").exists(),
            has_resume_md=(resume_dir / f"{safe_name}.md").exists(),
            application=job.application,
        )
    finally:
        session.close()
