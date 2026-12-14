"""Flask application factory for the web dashboard."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError, version

from markupsafe import escape
from flask import Flask, jsonify, render_template, request, send_from_directory

from job_agent.config import Settings
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


def _cleanup_orphaned_runs(settings: Settings) -> None:
    """Runs still RUNNING at startup were killed mid-run; mark them failed.

    There is no heartbeat, so age is only a heuristic: the threshold is long
    enough that a live CLI run in another process is not mistaken for dead.
    """
    from job_agent.db.repository import AgentRunRepository
    from job_agent.db.session import get_session

    try:
        session = get_session(settings)
        try:
            count = AgentRunRepository(session).mark_orphaned_running(
                older_than=timedelta(hours=12)
            )
            session.commit()
            if count:
                log.warning("orphaned_runs_marked_failed", count=count)
        finally:
            session.close()
    except Exception as e:  # DB may not be initialised yet
        log.debug("orphaned_run_cleanup_skipped", error=str(e))


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Signed server-to-server webhooks: no browser, no Origin header.
_CSRF_EXEMPT_PREFIXES = ("/discord/",)


def _install_request_guards(app: Flask, settings: Settings) -> None:
    """CSRF / DNS-rebinding protection and security headers.

    The dashboard has no login, so anything that can reach it can approve jobs,
    trigger applications or change settings. Browsers attach ``Origin`` (and
    ``Sec-Fetch-Site``) to cross-site writes, so a state-changing request whose
    origin differs from the Host header is refused. Requests without either
    header (curl, tests) are not browser-driven and stay allowed.
    """
    from urllib.parse import urlparse

    from flask import abort

    bind_host = (settings.dashboard.host or "").strip().lower()
    loopback_only = bind_host in _LOOPBACK_HOSTS

    @app.before_request
    def _guard():
        host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
        if loopback_only and host and host not in _LOOPBACK_HOSTS:
            # DNS rebinding: a hostile page resolving its domain to 127.0.0.1.
            abort(400, "Unexpected Host header")
        if request.method not in _UNSAFE_METHODS:
            return None
        if request.path.startswith(_CSRF_EXEMPT_PREFIXES):
            return None
        if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            abort(403, "Cross-site request refused")
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if origin and origin != "null":
            if urlparse(origin).netloc.lower() != request.host.lower():
                abort(403, "Cross-origin request refused")
        elif origin == "null":
            abort(403, "Cross-origin request refused")
        return None

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp


def create_app(settings: Settings | None = None) -> Flask:
    """Create and configure the Flask application."""
    if settings is None:
        from job_agent.config import load_settings

        settings = load_settings()

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    if settings.flask_secret_key == "change-me":
        log.warning(
            "flask_secret_key is the default 'change-me' value; generating a "
            "random key for this process. Sessions will not survive restarts. "
            "Set JOB_AGENT_FLASK_SECRET_KEY (or flask_secret_key in config) "
            "for production use."
        )
        app.config["SECRET_KEY"] = secrets.token_hex(32)
    else:
        app.config["SECRET_KEY"] = settings.flask_secret_key
    app.config["SETTINGS"] = settings

    _install_request_guards(app, settings)

    # Custom Jinja2 filters
    def from_json(value):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return []

    app.jinja_env.filters["from_json"] = from_json
    app.jinja_env.globals["now"] = lambda: datetime.now(timezone.utc)

    from job_agent.dashboard import formatting

    formatting.register(app)

    # Make settings available in templates
    @app.context_processor
    def inject_settings():
        return {"settings": settings, "nav_queue_count": _nav_queue_count}

    def _nav_queue_count() -> int:
        """Jobs badge: the shared queue count (same as the strip, Queue and Overview)."""
        from job_agent.dashboard.routes.feed import queue_counts
        from job_agent.db.session import get_session

        try:
            session = get_session(settings)
            try:
                return queue_counts(session)["queued"]
            finally:
                session.close()
        except Exception:  # DB not initialised yet: no badge rather than a 500
            return 0

    @app.route("/favicon.ico")
    def favicon_ico():
        return send_from_directory(
            app.static_folder, "favicon.ico", mimetype="image/x-icon"
        )

    # Register routes
    from job_agent.dashboard.routes.overview import bp as overview_bp
    from job_agent.dashboard.routes.jobs import bp as jobs_bp
    from job_agent.dashboard.routes.queue import bp as queue_bp
    from job_agent.dashboard.routes.applications import bp as applications_bp
    from job_agent.dashboard.routes.outreach import bp as outreach_bp
    from job_agent.dashboard.routes.analytics import bp as analytics_bp
    from job_agent.dashboard.routes.settings_page import bp as settings_bp

    from job_agent.dashboard.routes.feed import bp as feed_bp

    app.register_blueprint(feed_bp)
    app.register_blueprint(overview_bp)
    app.register_blueprint(jobs_bp, url_prefix="/jobs")
    app.register_blueprint(queue_bp, url_prefix="/queue")
    app.register_blueprint(applications_bp, url_prefix="/applications")
    app.register_blueprint(outreach_bp, url_prefix="/outreach")
    app.register_blueprint(analytics_bp, url_prefix="/analytics")
    app.register_blueprint(settings_bp, url_prefix="/settings")

    from job_agent.dashboard.routes.actions import bp as actions_bp
    from job_agent.dashboard.routes.discord_webhook import bp as discord_bp
    from job_agent.dashboard.routes.runs import bp as runs_bp

    app.register_blueprint(actions_bp, url_prefix="/actions")
    app.register_blueprint(discord_bp, url_prefix="/discord")
    app.register_blueprint(runs_bp, url_prefix="/runs")

    _cleanup_orphaned_runs(settings)

    def _wants_fragment() -> bool:
        return bool(request.headers.get("HX-Request"))

    @app.errorhandler(404)
    def not_found(error):
        if _wants_fragment():
            return '<div class="alert alert-danger">Not found</div>', 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(400)
    def bad_request(error):
        message = getattr(error, "description", None) or "Bad request"
        if _wants_fragment():
            return f'<div class="alert alert-danger">{escape(message)}</div>', 400
        return (
            render_template("errors/404.html", title="Bad request", message=message),
            400,
        )

    # Health check
    @app.route("/health")
    def health():
        try:
            app_version = version("job-agent")
        except PackageNotFoundError:
            app_version = "unknown"
        return jsonify({"status": "ok", "version": app_version})

    # Teardown session
    @app.teardown_appcontext
    def shutdown_session(exception=None):
        pass  # Sessions are managed per-request in routes

    return app
