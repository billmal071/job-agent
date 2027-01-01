"""Review queue routes with HTMX approve/reject endpoints."""

from __future__ import annotations

from markupsafe import escape
from flask import Blueprint, render_template, current_app, request, jsonify

from job_agent.db.session import get_session
from job_agent.db.repository import JobRepository
from sqlalchemy import select

from job_agent.db.models import Job, JobStatus
from job_agent.dashboard.routes.feed import (
    STATUS_GROUPS,
    queue_counts,
    selected_profile_id,
)
from job_agent.platforms.api.base import is_api_platform
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("queue", __name__)

QUEUE_PAGE = 100


def _queue_page(session, offset: int, limit: int) -> list[Job]:
    stmt = (
        select(Job)
        .where(Job.status.in_(STATUS_GROUPS["queued"]))
        .order_by(Job.discovered_at.desc(), Job.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(session.scalars(stmt).all())


@bp.route("/")
def index():
    """Queue: the same jobs the feed counts as "Queued" (shared STATUS_GROUPS)."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        counts = queue_counts(
            session, selected_profile_id(current_app.config["SETTINGS"])
        )
        statuses = STATUS_GROUPS["queued"]
        ctx = {
            "f": {"bookmarked": False, "status": "queued"},
            "visible_statuses": [s.value for s in statuses],
            "queue_count": counts["queued"],
            "awaiting_count": counts["awaiting"],
            "manual_count": counts["manual"],
            "approved_count": counts["approved"],
        }
        # "Show more" appends the next page in place (htmx); ?n=N is the plain
        # link fallback that re-renders the first N rows.
        offset = max(0, request.args.get("offset", 0, type=int) or 0)
        if request.headers.get("HX-Request") and offset:
            jobs = _queue_page(session, offset, QUEUE_PAGE)
            shown = offset + len(jobs)
            return render_template(
                "queue/_items.html",
                jobs=jobs,
                shown_count=shown,
                next_offset=shown,
                **ctx,
            )
        limit = request.args.get("n", QUEUE_PAGE, type=int) or QUEUE_PAGE
        limit = max(QUEUE_PAGE, min(limit, 2000))
        jobs = _queue_page(session, 0, limit)
        return render_template(
            "queue/index.html",
            jobs=jobs,
            shown_count=len(jobs),
            next_offset=len(jobs),
            next_limit=limit + QUEUE_PAGE,
            **ctx,
        )
    finally:
        session.close()


@bp.route("/summary/<part>")
def summary(part: str):
    """Queue header pieces (counts line / action buttons), refreshed live."""
    if part not in ("sub", "actions"):
        return "", 404
    session = get_session(current_app.config["SETTINGS"])
    try:
        counts = queue_counts(
            session, selected_profile_id(current_app.config["SETTINGS"])
        )
        return render_template(
            f"queue/_{part}.html",
            queue_count=counts["queued"],
            awaiting_count=counts["awaiting"],
            manual_count=counts["manual"],
            approved_count=counts["approved"],
        )
    finally:
        session.close()


@bp.route("/approve/<int:job_id>", methods=["POST"])
def approve(job_id: int):
    """Approve a queued job. Returns an HTMX HTML snippet."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        job = job_repo.get_by_id(job_id)
        if job is None:
            return '<div class="alert alert-danger">Job not found</div>', 404
        if is_api_platform(job.platform.value):
            return (
                '<div class="alert alert-warning">API-source jobs have no automated '
                "applicator. Open the posting and use Mark applied instead.</div>",
                409,
            )
        job_repo.update_status(job_id, JobStatus.APPROVED)
        session.commit()

        return (
            f'<div class="alert alert-success" id="job-row-{job_id}">'
            f"Approved: {escape(job.title)} @ {escape(job.company)}"
            f"</div>",
            200,
            {"HX-Trigger": "feedstats"},
        )
    except Exception as e:
        session.rollback()
        log.warning("approve_failed", job_id=job_id, error=str(e))
        return '<div class="alert alert-danger">Failed to approve job</div>', 500
    finally:
        session.close()


@bp.route("/approve-all", methods=["POST"])
def approve_all():
    """Approve all queued jobs at once. Returns an HTMX HTML snippet."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        queued_jobs = job_repo.list_queued(limit=1000)
        count = 0
        skipped_api = 0
        for job in queued_jobs:
            if is_api_platform(job.platform.value):
                skipped_api += 1
                continue
            job_repo.update_status(job.id, JobStatus.APPROVED)
            count += 1
        session.commit()
        note = (
            f" ({skipped_api} API job{'s' if skipped_api != 1 else ''} left for "
            f"manual apply)"
            if skipped_api
            else ""
        )
        return (
            f'<div class="alert alert-success">'
            f"Approved {count} job{'s' if count != 1 else ''}{note}"
            f"</div>",
            200,
            {"HX-Trigger": "feedstats"},
        )
    except Exception as e:
        session.rollback()
        log.warning("approve_all_failed", error=str(e))
        return '<div class="alert alert-danger">Failed to approve jobs</div>', 500
    finally:
        session.close()


@bp.route("/bulk-action", methods=["POST"])
def bulk_action():
    """Approve or reject multiple queued jobs. Expects JSON {action, job_ids}."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        data = request.get_json(silent=True) or {}
        action = data.get("action")
        job_ids = data.get("job_ids", [])

        if action not in ("approve", "reject"):
            return jsonify(ok=False, message="Invalid action"), 400
        if not job_ids or not isinstance(job_ids, list):
            return jsonify(ok=False, message="No jobs selected"), 400

        target_status = (
            JobStatus.APPROVED if action == "approve" else JobStatus.REJECTED
        )
        job_repo = JobRepository(session)
        count = 0
        skipped_api = 0
        for raw in job_ids:
            # Accept ints and digit strings ("42"); ignore anything else.
            if isinstance(raw, bool):
                continue
            if isinstance(raw, int):
                jid = raw
            elif isinstance(raw, str) and raw.strip().isdigit():
                jid = int(raw.strip())
            else:
                continue
            job = job_repo.get_by_id(jid)
            if job is None:
                continue
            if action == "approve" and is_api_platform(job.platform.value):
                skipped_api += 1
                continue
            job_repo.update_status(jid, target_status)
            count += 1
        session.commit()

        verb = "Approved" if action == "approve" else "Rejected"
        message = f"{verb} {count} job{'s' if count != 1 else ''}"
        if skipped_api:
            message += f" ({skipped_api} API job{'s' if skipped_api != 1 else ''} need a manual apply)"
        return jsonify(ok=True, message=message, skipped_api=skipped_api)
    except Exception as e:
        session.rollback()
        log.warning("bulk_action_failed", error=str(e))
        return jsonify(ok=False, message="Failed to process bulk action"), 500
    finally:
        session.close()


@bp.route("/reject/<int:job_id>", methods=["POST"])
def reject(job_id: int):
    """Reject a queued job. Returns an HTMX HTML snippet."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        job = job_repo.update_status(job_id, JobStatus.REJECTED)
        session.commit()

        if job is None:
            return '<div class="alert alert-danger">Job not found</div>', 404

        return (
            f'<div class="alert alert-warning" id="job-row-{job_id}">'
            f"Rejected: {escape(job.title)} @ {escape(job.company)}"
            f"</div>",
            200,
            {"HX-Trigger": "feedstats"},
        )
    except Exception as e:
        session.rollback()
        log.warning("reject_failed", job_id=job_id, error=str(e))
        return '<div class="alert alert-danger">Failed to reject job</div>', 500
    finally:
        session.close()
