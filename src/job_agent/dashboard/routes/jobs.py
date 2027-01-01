"""Job listing and detail routes."""

from __future__ import annotations

import math
from pathlib import Path
from urllib.parse import urlsplit

from markupsafe import escape
from flask import Blueprint, render_template, request, current_app, send_file

from job_agent.dashboard.documents import find_resume_pdf, flat_name
from job_agent.db.session import get_session
from job_agent.db.repository import JobRepository
from job_agent.db.models import JobStatus, Platform
from job_agent.utils.json_helpers import parse_json_list
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

bp = Blueprint("jobs", __name__)

PER_PAGE = 50


def _percent_to_fraction(value: float | None) -> float | None:
    if value is None or math.isnan(value):
        return None
    return max(0.0, min(100.0, value)) / 100


def page_args_filters(args) -> dict:
    """Active list filters (everything except paging)."""
    return {
        k: v
        for k, v in args.items()
        if k in ("platform", "status", "bookmarked", "score_min", "score_max") and v
    }


# Pages a job detail may return to (a safe, same-origin allow-list).
_BACK_PATHS = ("/", "/jobs", "/jobs/", "/queue", "/queue/")


def safe_back_url(candidate: str | None, host: str | None = None) -> str | None:
    """A same-origin list URL to return to, or None. Never an open redirect."""
    if not candidate:
        return None
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        # Absolute (Referer): only accept our own host over http(s).
        if parts.scheme not in ("http", "https") or parts.netloc != host:
            return None
    path = parts.path or "/"
    if "\\" in candidate or not path.startswith("/") or path.startswith("//"):
        return None
    if path not in _BACK_PATHS:
        return None
    return path + (f"?{parts.query}" if parts.query else "")


@bp.route("/")
def index():
    """Filterable table of all jobs."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)

        # Filter parameters
        platform_filter = request.args.get("platform")
        status_filter = request.args.get("status")
        bookmark_filter = request.args.get("bookmarked")
        # Percent (0-100), the same scale as the feed's Match filter; scores are
        # stored 0-1.
        score_min = _percent_to_fraction(request.args.get("score_min", type=float))
        score_max = _percent_to_fraction(request.args.get("score_max", type=float))
        page = max(1, request.args.get("page", 1, type=int) or 1)

        platform = None
        if platform_filter:
            try:
                platform = Platform(platform_filter)
            except ValueError:
                pass

        status = None
        if status_filter:
            try:
                status = JobStatus(status_filter)
            except ValueError:
                pass

        bookmarked = True if bookmark_filter == "1" else None
        filters = dict(
            platform=platform,
            status=status,
            bookmarked=bookmarked,
            score_min=score_min,
            score_max=score_max,
        )
        total = job_repo.count_all(**filters)
        total_pages = max(1, math.ceil(total / PER_PAGE))
        page = min(page, total_pages)
        jobs = job_repo.list_all(
            limit=PER_PAGE, offset=(page - 1) * PER_PAGE, **filters
        )

        return render_template(
            "jobs/index.html",
            jobs=jobs,
            platforms=Platform,
            statuses=JobStatus,
            current_platform=platform_filter or "",
            current_status=status_filter or "",
            current_score_min=request.args.get("score_min", type=float),
            current_score_max=request.args.get("score_max", type=float),
            filtered=bool(page_args_filters(request.args)),
            current_bookmarked=bookmark_filter or "",
            page=page,
            total=total,
            total_pages=total_pages,
            first_shown=(page - 1) * PER_PAGE + 1 if total else 0,
            last_shown=(page - 1) * PER_PAGE + len(jobs),
            page_args={
                k: v
                for k, v in request.args.items(multi=True)
                if k != "page" and v != ""
            },
        )
    finally:
        session.close()


@bp.route("/<int:job_id>/bookmark", methods=["POST"])
def toggle_bookmark(job_id: int):
    """Toggle bookmark on a job. Returns HTMX snippet."""
    session = get_session(current_app.config["SETTINGS"])
    try:
        job_repo = JobRepository(session)
        job = job_repo.toggle_bookmark(job_id)
        session.commit()

        if job is None:
            return '<span class="text-muted">Not found</span>', 404

        icon = "bi-bookmark-fill" if job.bookmarked else "bi-bookmark"
        cls = "btn-warning" if job.bookmarked else "btn-ghost"
        return (
            f'<button class="btn {cls} btn-sm" '
            f'hx-post="/jobs/{job_id}/bookmark" '
            f'hx-swap="outerHTML" title="Toggle bookmark">'
            f'<i class="bi {icon}"></i></button>'
        )
    except Exception as e:
        session.rollback()
        log.warning("bookmark_toggle_failed", job_id=job_id, error=str(e))
        return '<span class="text-muted">Error</span>', 500
    finally:
        session.close()


@bp.route("/<int:job_id>")
def detail(job_id: int):
    """Job detail page with match result."""
    settings = current_app.config["SETTINGS"]
    session = get_session(settings)
    try:
        job_repo = JobRepository(session)
        job = job_repo.get_by_id(job_id)

        if job is None:
            return render_template(
                "errors/404.html",
                title="Job not found",
                message="This job does not exist (it may have been removed).",
            ), 404

        match_result = job.match_result
        matched_skills = []
        missing_skills = []
        red_flags = []

        if match_result:
            matched_skills = parse_json_list(match_result.matched_skills)
            missing_skills = parse_json_list(match_result.missing_skills)
            red_flags = parse_json_list(match_result.red_flags)

        # Check for existing tailored resume
        resume_dir = Path(settings.data_dir / "resumes")
        safe_name = f"{job.company}_{job.external_id}".replace(" ", "_")[:60]
        existing_md = resume_dir / f"{safe_name}.md"

        back_url = (
            safe_back_url(request.args.get("back"))
            or safe_back_url(request.referrer, request.host)
            or "/"
        )
        return render_template(
            "jobs/detail.html",
            back_url=back_url,
            job=job,
            match=match_result,
            matched_skills=matched_skills,
            missing_skills=missing_skills,
            red_flags=red_flags,
            has_resume_pdf=find_resume_pdf(settings, job) is not None,
            has_resume_md=existing_md.exists(),
        )
    finally:
        session.close()


@bp.route("/<int:job_id>/preview-resume", methods=["POST"])
def preview_resume(job_id: int):
    """Generate a tailored resume preview (markdown) via AI."""
    settings = current_app.config["SETTINGS"]
    session = get_session(settings)
    try:
        job_repo = JobRepository(session)
        job = job_repo.get_by_id(job_id)
        if job is None:
            return '<div class="alert alert-danger">Job not found</div>', 404

        matched_skills = parse_json_list(
            job.match_result.matched_skills if job.match_result else None
        )

        from job_agent.ai.client import AIClient
        from job_agent.ai.resume_tailor import ResumeTailor
        from job_agent.platforms.base import JobPosting

        ai_client = AIClient(settings)
        tailor = ResumeTailor(ai_client, settings)

        posting = JobPosting(
            external_id=job.external_id,
            platform=job.platform,
            title=job.title,
            company=job.company,
            location=job.location,
            description=job.description or "",
            url=job.url,
        )

        tailored_md = tailor.tailor(posting, matched_skills)

        # Save markdown draft for editing
        resume_dir = Path(settings.data_dir / "resumes")
        resume_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"{job.company}_{job.external_id}".replace(" ", "_")[:60]
        md_path = resume_dir / f"{safe_name}.md"
        md_path.write_text(tailored_md)

        # Return editable form
        return render_template(
            "jobs/_resume_editor.html",
            job=job,
            resume_md=tailored_md,
        )
    except Exception as e:
        return f'<div class="alert alert-danger">Error: {escape(str(e))}</div>', 500
    finally:
        session.close()


@bp.route("/<int:job_id>/save-resume", methods=["POST"])
def save_resume(job_id: int):
    """Save edited markdown and generate PDF."""
    settings = current_app.config["SETTINGS"]
    session = get_session(settings)
    try:
        job_repo = JobRepository(session)
        job = job_repo.get_by_id(job_id)
        if job is None:
            return '<div class="alert alert-danger">Job not found</div>', 404

        resume_md = request.form.get("resume_md", "")
        if not resume_md.strip():
            return '<div class="alert alert-danger">Resume content is empty</div>', 400

        from job_agent.ai.client import AIClient
        from job_agent.ai.resume_tailor import ResumeTailor

        ai_client = AIClient(settings)
        tailor = ResumeTailor(ai_client, settings)

        resume_dir = Path(settings.data_dir / "resumes")
        resume_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"{job.company}_{job.external_id}".replace(" ", "_")[:60]

        # Save markdown
        md_path = resume_dir / f"{safe_name}.md"
        md_path.write_text(resume_md)

        # Generate PDF
        pdf_path = str(resume_dir / f"{safe_name}.pdf")
        tailor.generate_pdf(resume_md, pdf_path)

        return (
            '<div class="alert alert-success">'
            "Resume saved and PDF generated. "
            f'<a href="/jobs/{job_id}/download-resume?source=preview" class="alert-link" target="_blank">'
            "Download PDF</a>"
            "</div>"
        )
    except Exception as e:
        return f'<div class="alert alert-danger">Error: {escape(str(e))}</div>', 500
    finally:
        session.close()


@bp.route("/<int:job_id>/download-resume")
def download_resume(job_id: int):
    """Download the generated PDF resume for a job."""
    settings = current_app.config["SETTINGS"]
    session = get_session(settings)
    try:
        job_repo = JobRepository(session)
        job = job_repo.get_by_id(job_id)
        if job is None:
            return "Job not found", 404

        safe_name = f"{job.company}_{job.external_id}".replace(" ", "_")[:60]
        if request.args.get("source") == "preview":
            # The PDF just generated by Save Resume, never an earlier attempt's.
            flat = Path(settings.data_dir) / "resumes" / f"{flat_name(job)}.pdf"
            pdf_path = flat if flat.is_file() else None
        else:
            pdf_path = find_resume_pdf(settings, job)

        if pdf_path is None:
            return "Resume PDF not found. Generate a preview first.", 404

        return send_file(
            str(pdf_path),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"resume_{safe_name}.pdf",
        )
    finally:
        session.close()
