"""Browser (Playwright) fixtures: a live dashboard on a throwaway SQLite file."""

from __future__ import annotations

import threading
from datetime import datetime

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from werkzeug.serving import make_server  # noqa: E402

from job_agent.config import Settings  # noqa: E402
from job_agent.dashboard.app import create_app  # noqa: E402
from job_agent.db.models import Base, Job, JobStatus, MatchResult, Platform  # noqa: E402
from job_agent.db.session import get_engine, get_session, reset_engine  # noqa: E402


def seed(settings) -> None:
    session = get_session(settings)
    rows = [
        ("li1", Platform.LINKEDIN, "Alpha Engineer", JobStatus.MATCHED, 0.9),
        ("li2", Platform.LINKEDIN, "Beta Engineer", JobStatus.MATCHED, 0.7),
        ("in1", Platform.INDEED, "Gamma Analyst", JobStatus.MATCHED, 0.5),
        ("gh1", Platform.GREENHOUSE, "Delta API Role", JobStatus.MATCHED, 0.85),
        ("gh2", Platform.LEVER, "Epsilon API Role", JobStatus.QUEUED, 0.8),
    ]
    for ext, plat, title, status, score in rows:
        job = Job(
            external_id=ext,
            platform=plat,
            title=title,
            company=f"Co {ext}",
            url=f"https://example.com/{ext}",
            status=status,
            description="desc",
            # A QUEUED API job counts as manual only once it was opened.
            opened_at=datetime(2026, 1, 1) if status == JobStatus.QUEUED else None,
        )
        session.add(job)
        session.flush()
        session.add(MatchResult(job_id=job.id, score=score, reasoning="Good fit."))
    session.commit()
    session.close()


@pytest.fixture(scope="session")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # browsers not installed in this environment
            pytest.skip(f"Chromium unavailable: {e}")
        yield b
        b.close()


@pytest.fixture()
def server(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import actions

    reset_engine()
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "me.yaml").write_text("name: me\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url=f"sqlite:///{tmp_path / 'e2e.db'}",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    seed(settings)
    app = create_app(settings)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_port}", settings, profiles
    srv.shutdown()
    thread.join(timeout=5)
    reset_engine()


@pytest.fixture()
def page(browser, server):
    ctx = browser.new_context(viewport={"width": 1300, "height": 900})
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    yield pg
    ctx.close()
