"""Application listing, CSV export, and retry routes."""

from __future__ import annotations

import csv
import io
import math

from datetime import datetime
from pathlib import Path

from markupsafe import escape
from flask import Blueprint, render_template, request, current_app, Response, send_file

from job_agent.db.session import get_session
from job_agent.db.repository import ApplicationRepository, JobRepository
from sqlalchemy import update

from job_agent.db import apply_state
from job_agent.db.models import Application, ApplicationStatus, Job, JobStatus
from job_agent.platforms.api.base import is_api_platform
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("applications", __name__)

PER_PAGE = 50


@bp.route("/")
def index():
    """List all submitted applications with status."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        app_repo = ApplicationRepository(session)

        status_filter = request.args.get("status")
        status = None
        if status_filter:
            try:
                status = ApplicationStatus(status_filter)
            except ValueError:
                pass

        status_counts = app_repo.count_by_status()
        total_all = sum(status_counts.values())
        total = status_counts.get(status.value, 0) if status else total_all
        total_pages = max(1, math.ceil(total / PER_PAGE))
        page = min(max(1, request.args.get("page", 1, type=int) or 1), total_pages)
        applications = app_repo.list_all(
            status=status, limit=PER_PAGE, offset=(page - 1) * PER_PAGE
        )

        return render_template(
            "applications/index.html",
            applications=applications,
            statuses=ApplicationStatus,
            current_status=status.value if status else "",
            status_counts=status_counts,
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
    """CSV export of all applications."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        app_repo = ApplicationRepository(session)
        applications = app_repo.list_all(limit=1_000_000)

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
            headers={"Content-Disposition": "attachment; filename=applications.csv"},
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
        earlier = application.error_message or ""
        history = (
            (
                f"{verb} after checking the platform"
                + (f"; earlier: {earlier}" if earlier else "")
            )[:500]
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
        # API-source jobs have no automated applicator: they go back to the
        # manual queue, never to a worker that cannot submit them.
        pre = job_repo.get_by_id(application.job_id)
        target_status = (
            JobStatus.QUEUED
            if pre is not None and is_api_platform(pre.platform.value)
            else JobStatus.APPROVED
        )
        moved = session.execute(
            update(Job)
            .where(
                Job.id == application.job_id,
                # An applied job is only reopened on an explicit, checked request,
                # and only while the job still matches the submitted record: a
                # newer Skip or Reject is the reviewer's decision and stands.
                (
                    Job.status.in_(
                        (
                            JobStatus.APPLIED,
                            JobStatus.APPROVED,
                            JobStatus.AUTO_APPROVED,
                            JobStatus.QUEUED,  # where Undo puts a job back
                        )
                    )
                    if reopen
                    # Retry never reverses a Skip or Reject either
                    else Job.status.not_in(
                        (JobStatus.APPLIED, JobStatus.SKIPPED, JobStatus.REJECTED)
                    )
                ),
                ~apply_state.live_attempt(),
            )
            .values(status=target_status, **apply_state.attempt_clear_values())
        )
        if not moved.rowcount:
            session.rollback()
            current = job_repo.get_by_id(application.job_id)
            if current is not None and current.status in (
                JobStatus.SKIPPED,
                JobStatus.REJECTED,
            ):
                return (
                    '<div class="alert alert-warning">'
                    f"The job was {current.status.value}; undo that first. "
                    "Nothing was reset.</div>",
                    409,
                )
            return (
                '<div class="alert alert-warning">'
                "This job was applied, skipped or is being processed since the page "
                "loaded; nothing was reset. Reload the page."
                "</div>",
                409,
            )
        session.commit()
        job = job_repo.get_by_id(application.job_id)

        job_title = escape(job.title if job else "Unknown")
        if target_status == JobStatus.QUEUED:
            how = "It is back in the manual queue: open the posting and apply by hand."
        else:
            how = 'Run "Apply Approved" to process.'
        return (
            f'<div class="alert alert-success">'
            f"Retrying: {job_title}. {how}"
            f"</div>"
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
