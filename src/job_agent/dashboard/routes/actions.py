"""Action routes for triggering pipeline operations from the dashboard."""

from __future__ import annotations

from pathlib import Path

from flask import Blueprint, current_app, request
from markupsafe import escape

from job_agent.dashboard.tasks import task_runner

bp = Blueprint("actions", __name__)

# Resolved against the project root, not the cwd, so the dashboard finds the
# profiles no matter where it was launched from.
PROJECT_ROOT = Path(__file__).resolve().parents[4]
PROFILES_DIR = PROJECT_ROOT / "config" / "profiles"


def profiles_dir() -> Path:
    """Directory holding profile YAMLs (project root first, then the cwd)."""
    if PROFILES_DIR.is_dir():
        return PROFILES_DIR
    cwd_dir = Path.cwd() / "config" / "profiles"
    return cwd_dir if cwd_dir.is_dir() else PROFILES_DIR


def profiles_dir_display() -> str:
    """Profiles directory for user-facing text: relative, never the absolute path."""
    d = profiles_dir()
    for base in (PROJECT_ROOT, Path.cwd()):
        try:
            return d.relative_to(base).as_posix()
        except ValueError:
            continue
    return "config/profiles"


def _get_profiles() -> list[str]:
    """Return list of available profile YAML filenames (excluding example)."""
    d = profiles_dir()
    if not d.is_dir():
        return []
    return sorted(f.name for f in d.glob("*.yaml") if f.name != "example.yaml")


def no_profile_message() -> str:
    return (
        f"No profile found in {profiles_dir_display()}. Copy example.yaml there to "
        "<name>.yaml and edit it."
    )


def _no_profile_response():
    return (
        '<div id="action-status" class="run-status"><div class="alert alert-danger">'
        f"{escape(no_profile_message())}</div></div>",
        400,
    )


def default_profile_name(settings=None) -> str:
    """Profile filename to preselect: the one used by the latest run, else the first."""
    profiles = _get_profiles()
    if not profiles:
        return ""
    if settings is not None:
        try:
            from job_agent.db.repository import AgentRunRepository
            from job_agent.db.session import get_session

            session = get_session(settings)
            try:
                for run in AgentRunRepository(session).get_latest(limit=20):
                    name = Path(run.profile_name or "").name
                    if name in profiles:
                        return name
            finally:
                session.close()
        except Exception:  # pragma: no cover - fall back to alphabetical
            pass
    return profiles[0]


def _resolve_profile_path(profile_name: str | None = None, settings=None) -> str:
    """Resolve a profile name to its file path (default: last used, else first)."""
    profiles = _get_profiles()
    if profile_name and profile_name in profiles:
        return str(profiles_dir() / profile_name)
    default = default_profile_name(settings)
    return str(profiles_dir() / default) if default else ""


@bp.route("/apply-approved", methods=["POST"])
def apply_approved():
    """Start apply-approved in a background thread."""
    settings = current_app.config["SETTINGS"]
    requested = (request.form.get("profile") or "").strip()
    if requested and requested not in _get_profiles():
        # Never run another profile's approvals because the chosen one vanished.
        return (
            '<div id="action-status"><div class="alert alert-danger">'
            f"Profile {escape(requested)} is not available; reload the page."
            "</div></div>",
            400,
        )
    profile_path = _resolve_profile_path(requested, settings)

    if not profile_path:
        return _no_profile_response()

    from job_agent.orchestrator.pipeline import apply_approved as _apply_approved

    # Named after the selected profile so the status shown is that profile's.
    # One Apply Approved at a time across profiles (they share the browser
    # session and blank-owner jobs); the check-and-register is atomic.
    label = Path(profile_path).stem
    name = f"Apply Approved ({label})"
    task_id, started = task_runner.run_exclusive(
        name, _apply_approved, settings, profile_path, exclusive_group="apply-approved"
    )
    if not started:
        info = task_runner.get_status(task_id) or {}
        running = info.get("name") if isinstance(info, dict) else None
        if isinstance(running, str) and running != name:
            # Another profile's run holds the slot: say so instead of showing
            # its progress as if it were the selected profile's.
            return (
                '<div id="action-status"><div class="alert alert-warning">'
                '<i class="bi bi-exclamation-triangle"></i> '
                f"{escape(running)} is still running, so nothing was started for "
                f"{escape(label)}. Try again when it finishes.</div></div>"
            )
        # Same profile already running: keep polling it.
    return _status_snippet(task_id)


@bp.route("/run-pipeline", methods=["POST"])
def run_pipeline():
    """Start the full pipeline in a background thread."""
    settings = current_app.config["SETTINGS"]
    profile_name = request.form.get("profile")
    platform = request.form.get("platform") or None
    profile_path = _resolve_profile_path(profile_name, settings)

    if not profile_path:
        return _no_profile_response()

    from job_agent.orchestrator.engine import OrchestratorEngine

    engine = OrchestratorEngine(settings)
    task_id = task_runner.run(
        "Run Pipeline",
        engine.run_once,
        profile_path,
        platform,
        skip_activity_check=True,
        on_progress=task_runner.report,
    )

    return _status_snippet(task_id)


@bp.route("/discover-only", methods=["POST"])
def discover_only():
    """Start discovery-only (no applications) in a background thread."""
    settings = current_app.config["SETTINGS"]
    profile_name = request.form.get("profile")
    platform = request.form.get("platform") or None
    profile_path = _resolve_profile_path(profile_name, settings)

    if not profile_path:
        return _no_profile_response()

    from job_agent.orchestrator.engine import OrchestratorEngine

    engine = OrchestratorEngine(settings)
    task_id = task_runner.run(
        "Search Only",
        engine.run_once,
        profile_path,
        platform,
        skip_activity_check=True,
        discover_only=True,
        on_progress=task_runner.report,
    )

    return _status_snippet(task_id)


@bp.route("/cancel/<task_id>", methods=["POST"])
def cancel(task_id: str):
    """Cancel a running task."""
    if task_runner.cancel(task_id):
        return (
            '<div id="action-status">'
            '<div class="alert alert-warning">'
            '<i class="bi bi-x-circle"></i> Task cancelled.'
            "</div></div>"
        )
    return (
        '<div id="action-status">'
        '<div class="alert alert-danger">Task not found or already finished.</div>'
        "</div>"
    )


@bp.route("/test-login", methods=["POST"])
def test_login():
    """Test login for a platform in a background thread."""
    settings = current_app.config["SETTINGS"]
    platform_name = request.form.get("platform", "")

    if not platform_name:
        return '<span class="badge badge-red">No platform</span>'

    from job_agent.platforms.api.base import is_api_platform

    if is_api_platform(platform_name):
        return '<span class="badge badge-green">API source, no login needed</span>'

    def _test(settings, plat_name):
        from job_agent.browser.manager import BrowserManager
        from job_agent.db.models import Platform
        from job_agent.db.repository import CredentialRepository
        from job_agent.db.session import get_session
        from job_agent.orchestrator.pipeline import get_platform_driver
        from job_agent.utils.crypto import decrypt

        session = get_session(settings)
        try:
            cred = CredentialRepository(session).get(Platform(plat_name))
            if not cred:
                return {"ok": False, "message": f"No credentials for {plat_name}"}

            with BrowserManager(settings) as browser:
                driver = get_platform_driver(plat_name, settings, browser)
                driver.login(cred.username, decrypt(cred.encrypted_password))
                driver.close()
            return {"ok": True, "message": f"{plat_name} login successful"}
        except Exception as e:
            return {"ok": False, "message": str(e)[:200]}
        finally:
            session.close()

    task_id = task_runner.run(
        f"Test Login ({platform_name})", _test, settings, platform_name
    )
    return _status_snippet(task_id)


@bp.route("/status/<task_id>")
def status(task_id: str):
    """Return an HTMX snippet with the current task status."""
    info = task_runner.get_status(task_id)
    if info is None:
        return (
            '<div id="action-status" class="run-status"><div class="alert alert-warning">'
            '<i class="bi bi-exclamation-triangle"></i> This run was lost (the '
            "dashboard restarted or the task expired). Check Runs for its outcome."
            "</div></div>",
            404,
        )

    return _render_status(info)


def _status_snippet(task_id: str) -> str:
    """Return the initial polling snippet for a newly started task."""
    return (
        f'<div id="action-status" '
        f'hx-get="/actions/status/{escape(task_id)}" '
        f'hx-trigger="every 2s" '
        f'hx-swap="outerHTML">'
        f'<div class="alert alert-info" style="display:flex;align-items:center;gap:0.5rem;">'
        f'<span class="spinner"></span> Starting &mdash; this can take a few minutes...'
        f"</div></div>"
    )


def _progress_detail(progress: dict) -> str:
    """Per-platform status lines and warnings for a running task."""
    parts = []
    platforms = progress.get("platforms") or {}
    if platforms:
        items = "".join(
            f"<li><strong>{escape(str(name).title())}</strong>: {escape(str(text))}</li>"
            for name, text in platforms.items()
        )
        parts.append(f'<ul class="run-platforms">{items}</ul>')
    for warning in progress.get("warnings") or []:
        parts.append(
            f'<div class="alert alert-warning run-warning">'
            f'<i class="bi bi-exclamation-triangle"></i> {escape(str(warning))}</div>'
        )
    return "".join(parts)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _render_apply_approved(info: dict, result: dict) -> str:
    """Plain-language outcome of an Apply Approved run (counts, then why)."""
    applied = int(result.get("applied", 0))
    failed = int(result.get("failed", 0))
    skipped = int(result.get("skipped", 0))
    if result.get("dry_run"):
        summary = (
            f"Dry run, nothing submitted: {applied} would be applied, {skipped} skipped"
        )
    else:
        summary = f"{applied} applied, {failed} failed, {skipped} skipped"
    extra = [f"Failed: {f}" for f in (result.get("failures") or [])[:5]]
    extra += list(result.get("notes") or [])
    others = int(result.get("other_profiles", 0))
    if others:
        extra.append(
            f"{_plural(others, 'approved job')} "
            f"{'belongs' if others == 1 else 'belong'} to other profiles (not applied)"
        )
    # Late and unsaved submissions are already listed per job in the notes.
    if failed and not applied:
        kind, icon, verb = "danger", "exclamation-triangle", "finished with failures"
    elif failed or extra or not applied:
        kind, icon, verb = "warning", "exclamation-triangle", "completed with warnings"
    else:
        kind, icon, verb = "success", "check-circle", "completed"
    if not (applied or failed or skipped or extra):
        extra.append("no approved jobs were waiting for this profile")
    items = "".join(f"<li>{escape(str(n))}</li>" for n in extra)
    return (
        f'<div id="action-status" data-terminal="1">'
        f'<div class="alert alert-{kind}">'
        f'<i class="bi bi-{icon}"></i> '
        f"{escape(info['name'])} {verb} &mdash; {escape(summary)}."
        + (f'<ul class="run-notes">{items}</ul>' if items else "")
        + f"</div>{_progress_detail(info.get('progress') or {})}</div>"
    )


def _render_status(info: dict) -> str:
    """Render a status snippet based on task state."""
    task_id = info["task_id"]
    status = info["status"]

    if status == "running":
        progress = info.get("progress", {})
        detail_html = _progress_detail(progress)
        phase_text = ""
        cancel_btn = (
            f' <button class="btn btn-ghost btn-sm" '
            f'hx-post="/actions/cancel/{escape(task_id)}" '
            f'hx-target="#action-status" '
            f'hx-swap="outerHTML" '
            f'style="margin-left:auto;">'
            f'<i class="bi bi-x-circle"></i> Cancel'
            f"</button>"
        )
        return (
            f'<div id="action-status" '
            f'hx-get="/actions/status/{escape(task_id)}" '
            f'hx-trigger="every 2s" '
            f'hx-swap="outerHTML">'
            f'<div class="alert alert-info" style="display:flex;align-items:center;gap:0.5rem;">'
            f'<span class="spinner"></span> {escape(info["name"])} running{phase_text}...'
            f"{cancel_btn}"
            f"</div>{detail_html}</div>"
        )
    elif status == "completed":
        result = info.get("result", {})
        if isinstance(result, dict) and "not_tried" in result:
            return _render_apply_approved(info, result)
        others = result.get("other_profiles", 0) if isinstance(result, dict) else 0
        details = (
            ", ".join(
                f"{k}: {v}"
                for k, v in result.items()
                if k
                not in (
                    "failed_platforms",
                    "searched_platforms",
                    "other_profiles",
                    "unsaved_results",
                    "late_submissions",
                )
            )
            if isinstance(result, dict)
            else str(result)
        )
        if others:
            # Approved jobs owned by another profile are left untouched.
            details += (
                f"; {others} approved job{'s' if others != 1 else ''} "
                "belong to other profiles (not applied)"
            )
        late = result.get("late_submissions", 0) if isinstance(result, dict) else 0
        if late:
            details += (
                f"; {late} application{'s' if late != 1 else ''} submitted before "
                "your Skip/Undo took effect (your decision was kept; see Applications)"
            )
        unsaved = result.get("unsaved_results", 0) if isinstance(result, dict) else 0
        if unsaved:
            details += (
                f"; {unsaved} application result{'s' if unsaved != 1 else ''} "
                "could not be saved: check the platform before running again"
            )
        if unsaved or late:
            if not (isinstance(result, dict) and "failed_platforms" in result):
                return (
                    f'<div id="action-status" data-terminal="1">'
                    f'<div class="alert alert-warning">'
                    f'<i class="bi bi-exclamation-triangle"></i> '
                    f"{escape(info['name'])} completed with warnings &mdash; "
                    f"{escape(details)}"
                    f"</div>{_progress_detail(info.get('progress') or {})}</div>"
                )
        if isinstance(result, dict) and "failed_platforms" in result:
            from job_agent.orchestrator.pipeline import run_outcome

            outcome, message = run_outcome(result)
            if outcome == "failed":
                # Stored as FAILED: never show this as a success or warning.
                return (
                    f'<div id="action-status" data-terminal="1">'
                    f'<div class="alert alert-danger">'
                    f'<i class="bi bi-exclamation-triangle"></i> '
                    f"{escape(info['name'])} failed: {escape(message)}"
                    f"</div>{_progress_detail(info.get('progress') or {})}</div>"
                )
            if result.get("notes") or result.get("failed_platforms"):
                return (
                    f'<div id="action-status">'
                    f'<div class="alert alert-warning">'
                    f'<i class="bi bi-exclamation-triangle"></i> '
                    f"{escape(info['name'])} completed with warnings &mdash; "
                    f"{escape(details)}"
                    f"</div>{_progress_detail(info.get('progress') or {})}</div>"
                )
        return (
            f'<div id="action-status">'
            f'<div class="alert alert-success">'
            f'<i class="bi bi-check-circle"></i> '
            f"{escape(info['name'])} completed &mdash; {escape(details)}"
            f"</div>{_progress_detail(info.get('progress') or {})}</div>"
        )
    elif status == "cancelled":
        return (
            f'<div id="action-status">'
            f'<div class="alert alert-warning">'
            f'<i class="bi bi-x-circle"></i> '
            f"{escape(info['name'])} cancelled."
            f"</div></div>"
        )
    else:
        error = info.get("error", "Unknown error")
        return (
            f'<div id="action-status" data-terminal="1">'
            f'<div class="alert alert-danger">'
            f'<i class="bi bi-exclamation-triangle"></i> '
            f"{escape(info['name'])} failed: {escape(str(error))}"
            f"</div>{_progress_detail(info.get('progress') or {})}</div>"
        )
