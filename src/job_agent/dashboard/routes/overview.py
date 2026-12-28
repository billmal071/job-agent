"""Overview dashboard routes."""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, render_template, current_app

from job_agent.dashboard.routes.actions import _get_profiles, profiles_dir_display
from job_agent.dashboard.routes.actions import default_profile_name
from job_agent.dashboard.routes.feed import queue_counts, selected_profile_id
from job_agent.db.session import get_session
from job_agent.db.repository import (
    AgentRunRepository,
    ApplicationRepository,
    JobRepository,
)
from job_agent.db.models import ApplicationStatus

bp = Blueprint("overview", __name__)


@bp.route("/overview")
def index():
    """Overview page with summary cards and recent activity timeline."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        app_repo = ApplicationRepository(session)
        run_repo = AgentRunRepository(session)

        # Summary counts
        status_counts = job_repo.count_by_status()
        total_jobs = sum(status_counts.values())
        counts = queue_counts(
            session, selected_profile_id(current_app.config["SETTINGS"])
        )
        queue_size = counts["queued"]

        # Real totals from the DB (never a capped row list).
        # Same rows as the Applications page's All tab: deleted jobs excluded.
        app_counts = app_repo.count_by_status(job_deleted=False)
        total_applications = sum(app_counts.values())
        submitted = app_counts.get(ApplicationStatus.SUBMITTED.value, 0)
        confirmed = app_counts.get(ApplicationStatus.CONFIRMED.value, 0)
        failed = app_counts.get(ApplicationStatus.FAILED.value, 0)
        success_rate = (
            round((submitted + confirmed) / total_applications * 100, 1)
            if total_applications > 0
            else 0.0
        )

        # Follow-up reminders
        followups = app_repo.list_needing_followup(days=7)
        # applied_at comes back naive (UTC) from SQLite: compute ages here, not in
        # the template, so naive/aware datetimes are never mixed.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        followup_days = {
            a.id: (now - a.applied_at.replace(tzinfo=None)).days
            for a in followups
            if a.applied_at
        }

        # Recent activity from agent runs
        recent_runs = run_repo.get_latest(limit=20)

        # Available profiles for pipeline actions
        profiles = _get_profiles()

        return render_template(
            "overview/index.html",
            total_jobs=total_jobs,
            total_applications=total_applications,
            queue_size=queue_size,
            success_rate=success_rate,
            submitted=submitted,
            confirmed=confirmed,
            failed=failed,
            status_counts=status_counts,
            recent_runs=recent_runs,
            followups=followups,
            followup_days=followup_days,
            profiles=profiles,
            profiles_dir=profiles_dir_display(),
            approved_count=counts["approved"],
            default_profile=default_profile_name(current_app.config["SETTINGS"]),
        )
    finally:
        session.close()
