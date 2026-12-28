"""Application listing, CSV export, and retry routes."""

from __future__ import annotations

import csv
import io
import math

from datetime import datetime
from pathlib import Path

from flask import Blueprint, render_template, request, current_app, Response, send_file
from markupsafe import escape

from job_agent.db.session import get_session
from job_agent.db.repository import ApplicationRepository, JobRepository
from sqlalchemy import true as sa_true, update

from job_agent.db import apply_state
from job_agent.db.models import Application, ApplicationStatus, Job, JobStatus
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("applications", __name__)

PER_PAGE = 50


DELETED_VIEW = "job-deleted"


@bp.route("/")
def index():
    """List all submitted applications with status."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        app_repo = ApplicationRepository(session)

        status_filter = request.args.get("status")
        status = None
        # Rows whose job was deleted cannot be opened or retried: they get
        # their own tab, so every other tab's count matches the rows it lists.
        deleted_view = status_filter == DELETED_VIEW
        if status_filter and not deleted_view:
            try:
                status = ApplicationStatus(status_filter)
            except ValueError:
                pass

        status_counts = app_repo.count_by_status(job_deleted=False)
        deleted_count = sum(app_repo.count_by_status(job_deleted=True).values())
        total_all = sum(status_counts.values())
        if deleted_view:
            total = deleted_count
        else:
            total = status_counts.get(status.value, 0) if status else total_all
        total_pages = max(1, math.ceil(total / PER_PAGE))
        page = min(max(1, request.args.get("page", 1, type=int) or 1), total_pages)
        applications = app_repo.list_all(
            status=status,
            limit=PER_PAGE,
            offset=(page - 1) * PER_PAGE,
            job_deleted=deleted_view,
        )

        return render_template(
            "applications/index.html",
            applications=applications,
            statuses=ApplicationStatus,
            current_status=status.value if status else "",
            status_counts=status_counts,
            deleted_count=deleted_count,
            deleted_view=deleted_view,
            deleted_value=DELETED_VIEW,
            total=total,
            total_all=total_all,
            page=page,
            total_pages=total_pages,
            first_shown=(page - 1) * PER_PAGE + 1 if total else 0,
            last_shown=(page - 1) * PER_PAGE + len(applications),
        )
    finally:
        session.close()


@bp.route("/export")
def export():
    """CSV export of the selected Applications tab (All by default).

    Like the page, All and the status tabs leave out rows whose job was
    deleted; ``?status=job-deleted`` exports those.
    """
    session = get_session(current_app.config["SETTINGS"])
    try:
        app_repo = ApplicationRepository(session)
        status_filter = request.args.get("status") or ""
        deleted_view = status_filter == DELETED_VIEW
        status = None
        if status_filter and not deleted_view:
            try:
                status = ApplicationStatus(status_filter)
            except ValueError:
                pass
        applications = app_repo.list_all(
            status=status, limit=1_000_000, job_deleted=deleted_view
        )

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Application ID",
                "Job ID",
                "Job Title",
                "Company",
                "Platform",
                "Status",
                "Applied At",
                "Resume Path",
                "Cover Letter Path",
                "Error Message",
                "Created At",
            ]
        )

        for app in applications:
            job = app.job
            writer.writerow(
                [
                    app.id,
                    app.job_id,
                    job.title if job else "",
                    job.company if job else "",
                    job.platform.value if job else "",
                    app.status.value,
                    app.applied_at.isoformat() if app.applied_at else "",
                    app.resume_path,
                    app.cover_letter_path,
                    app.error_message,
                    app.created_at.isoformat() if app.created_at else "",
                ]
            )

        csv_content = output.getvalue()
        output.close()

        return Response(
            csv_content,
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename="
                + (
                    "applications-job-deleted.csv"
                    if deleted_view
                    else f"applications-{status.value}.csv"
                    if status
                    else "applications.csv"
                )
            },
        )
    finally:
        session.close()


@bp.route("/<int:app_id>/download-resume")
def download_resume(app_id: int):
    """Download the tailored resume for an application."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        application = session.get(Application, app_id)
        if application is None:
            return "Application not found", 404
        if not application.resume_path:
            return "No resume available for this application", 404

        resume_file = Path(application.resume_path)
        if not resume_file.exists():
            return "Resume file not found on disk", 404

        return send_file(
            str(resume_file),
            as_attachment=True,
            download_name=f"resume_{app_id}{resume_file.suffix}",
        )
    finally:
        session.close()


@bp.route("/<int:app_id>/download-cover-letter")
def download_cover_letter(app_id: int):
    """Download the cover letter for an application."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        application = session.get(Application, app_id)
        if application is None:
            return "Application not found", 404
        if not application.cover_letter_path:
            return "No cover letter available for this application", 404

        cl_file = Path(application.cover_letter_path)
        if not cl_file.exists():
            return "Cover letter file not found on disk", 404

        return send_file(
            str(cl_file),
            as_attachment=True,
            download_name=f"cover_letter_{app_id}{cl_file.suffix}",
        )
    finally:
        session.close()


@bp.route("/retry/<int:app_id>", methods=["POST"])
def retry(app_id: int):
    """Retry a failed application by resetting its status.

    Resets the application to PENDING and the job to APPROVED so the
    apply-approved pipeline will pick it up on the next run.
    """
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        application = session.get(Application, app_id)
        if application is None:
            return '<div class="alert alert-danger">Application not found</div>', 404

        if job_repo.get_by_id(application.job_id) is None:
            return (
                '<div class="alert alert-warning">The job behind this application '
                "was deleted, so it cannot be retried.</div>",
                409,
            )

        unconfirmed = (application.error_message or "").startswith(
            apply_state.UNCONFIRMED_NOTE
        )
        # Reopening a recorded submission (a row that assumed success) is only
        # for someone who checked the platform and found nothing was accepted.
        reopen = request.form.get("reopen") == "1"
        allowed = {ApplicationStatus.FAILED, ApplicationStatus.WITHDRAWN}
        if unconfirmed:
            allowed.add(ApplicationStatus.PENDING)  # a warning row awaiting a check
        if reopen:
            allowed.add(ApplicationStatus.SUBMITTED)
        if application.status not in allowed:
            return (
                '<div class="alert alert-warning">'
                f"Cannot retry: status is {application.status.value}"
                "</div>",
                400,
            )

        # The form submits the revision the reviewer saw; a changed row (a newer
        # attempt's result) is refused rather than acted on.
        try:
            seen = datetime.fromisoformat(request.form.get("rev", ""))
        except ValueError:
            return (
                '<div class="alert alert-warning">Reload the page and retry.</div>',
                400,
            )
        if (unconfirmed or reopen) and request.form.get("checked") != "1":
            return (
                '<div class="alert alert-warning">This application may already '
                "have been submitted. Check the platform first, then confirm "
                "that nothing was submitted.</div>",
                400,
            )
        # Compare-and-set against that exact failure: a second, slower Retry
        # (or one aimed at a newer result) finds the row changed and stops.
        # An unconfirmed note stays in the history.
        verb = "Reopened" if reopen else "Retried"
        history = (
            f"{verb} after checking the platform; earlier: {application.error_message}"[
                :500
            ]
            if (unconfirmed or reopen)
            else ""
        )
        reset = session.execute(
            update(Application)
            .where(
                Application.id == app_id,
                Application.updated_at == seen,
                Application.status.in_(tuple(allowed)),
            )
            .values(
                status=ApplicationStatus.PENDING, error_message=history, applied_at=None
            )
        )
        if not reset.rowcount:
            session.rollback()
            return (
                '<div class="alert alert-warning">'
                "This application changed since the page was loaded. Reload the page."
                "</div>",
                409,
            )
        # PENDING only labels "waiting to be retried"; it is not a lease.
        # The job goes back to APPROVED, immediately claimable, unless it was
        # applied meanwhile or a worker holds a live attempt on it.
        moved = session.execute(
            update(Job)
            .where(
                Job.id == application.job_id,
                # an applied job is only reopened on an explicit, checked request
                sa_true() if reopen else Job.status != JobStatus.APPLIED,
                ~apply_state.live_attempt(),
            )
            .values(status=JobStatus.APPROVED, **apply_state.attempt_clear_values())
        )
        if not moved.rowcount:
            session.rollback()
            return (
                '<div class="alert alert-warning">'
                "This job was applied or is being processed; nothing was reset."
                "</div>",
                409,
            )
        session.commit()
        job = job_repo.get_by_id(application.job_id)

        job_title = escape(job.title if job else "Unknown")
        return (
            f'<div class="alert alert-success">'
            f'{verb}: {job_title}. It is approved again; run "Apply approved" to '
            f"submit it.</div>"
            # Done: drop the button so a second click cannot hit a stale revision.
            f'<span id="app-action-{app_id}" hx-swap-oob="true"></span>'
            # Refresh the row: the old error and "Failed" badge no longer apply.
            f'<div id="app-error-{app_id}" hx-swap-oob="true" '
            f'class="text-sm text-secondary" style="white-space: normal; overflow-wrap: anywhere;"></div>'
            f'<span id="app-badge-{app_id}" hx-swap-oob="true" '
            f'class="badge badge-amber">Pending</span>'
        )
    except Exception as e:
        session.rollback()
        log.warning("retry_failed", app_id=app_id, error=str(e))
        return '<div class="alert alert-danger">Failed to retry application</div>', 500
    finally:
        session.close()
