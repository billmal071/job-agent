"""Locate a job's generated documents for the dashboard.

Submissions write their files under ``data_dir/attempts/<attempt_id>/`` and
record the path on the application; standalone previews still use the flat
``data_dir/resumes`` directory. Lookups prefer the recorded path and never
serve a file outside the data directory.
"""

from __future__ import annotations

from pathlib import Path

from job_agent.utils.filenames import document_stem


def flat_name(job) -> str:
    return document_stem(job.company, job.external_id)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def find_resume_pdf(settings, job) -> Path | None:
    """The PDF to show or serve for ``job``: the recorded one, else a preview."""
    data_dir = Path(settings.data_dir)
    app = getattr(job, "application", None)
    recorded = getattr(app, "resume_path", "") if app is not None else ""
    if recorded:
        candidate = Path(recorded)
        if (
            candidate.suffix.lower() == ".pdf"
            and _inside(candidate, data_dir)
            and candidate.is_file()
        ):
            return candidate
    flat = data_dir / "resumes" / f"{flat_name(job)}.pdf"
    return flat if flat.is_file() else None
