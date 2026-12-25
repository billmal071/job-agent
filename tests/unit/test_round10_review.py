"""Round 10 review fixes: refilter scoping, failed outcome, URI paths, regex."""

from __future__ import annotations


import pytest
from click.testing import CliRunner
from sqlalchemy import select
from sqlalchemy.engine import make_url

import job_agent.main as main_mod
from job_agent.config import DiscoveryConfig, Settings
from job_agent.dashboard.routes.actions import _render_status
from job_agent.db.models import Job, JobStatus, Platform
from job_agent.db.session import _sqlite_file_path, get_session, init_db, reset_engine
from job_agent.orchestrator.pipeline_steps import reapply_filters
from job_agent.utils.job_text import strip_exclusions

PROFILE = {
    "name": "me",
    "search": {"country": "United States", "experience_level": "senior"},
}
# Result of a run stored FAILED although one platform was searched.
FAILED_STATS = {
    "failed_platforms": ["linkedin"],
    "searched_platforms": 1,
    "ai_attempts": 1,
    "errors": 1,
    "notes": [],
}


@pytest.fixture
def session(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 't.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s
    s.close()
    reset_engine()


def _job(i, platform):
    return Job(
        external_id=f"x{i}",
        platform=platform,
        title="Backend Engineer",
        company=f"Co{i}",
        location="Indore, India",
        status=JobStatus.MATCHED,
        profile_name="me",
    )


def test_reapply_filters_scoped_to_requested_platforms(session):
    session.add_all([_job(1, Platform.LINKEDIN), _job(2, Platform.INDEED)])
    session.commit()
    cfg = DiscoveryConfig()
    stats = reapply_filters(
        session, PROFILE, cfg, profile_id="me", apply=True, platforms=["indeed"]
    )
    assert stats["skipped"] == 1
    status = {j.platform: j.status for j in session.scalars(select(Job))}
    assert status[Platform.INDEED] == JobStatus.SKIPPED
    assert status[Platform.LINKEDIN] == JobStatus.MATCHED
    empty = reapply_filters(
        session, PROFILE, cfg, profile_id="me", apply=True, platforms=[]
    )
    assert empty["checked"] == 0
    # The CLI path (no selector) still covers every platform.
    assert (
        reapply_filters(session, PROFILE, cfg, profile_id="me", apply=True)["skipped"]
        == 1
    )


def test_dashboard_failed_outcome_never_shows_warning():
    info = {
        "task_id": "t1",
        "name": "Run",
        "status": "completed",
        "result": FAILED_STATS,
    }
    html = _render_status(info)
    assert "alert-danger" in html and "warnings" not in html


def test_cli_once_exits_nonzero_on_failed_outcome_with_searched_platform(
    monkeypatch, tmp_path
):
    import job_agent.orchestrator.engine as engine

    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'c.db'}",
        flask_secret_key="t",
    )
    monkeypatch.setattr(
        engine.OrchestratorEngine, "run_once", lambda self, *a, **k: FAILED_STATS
    )
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    monkeypatch.setattr(main_mod, "init_db", lambda s: None)
    res = CliRunner().invoke(
        main_mod.cli, ["run", "-p", "x.yaml", "--platform", "linkedin", "--once"]
    )
    assert res.exit_code != 0
    assert "AI provider unavailable" in res.output


def test_file_prefix_without_uri_mode_is_literal_filename():
    assert str(_sqlite_file_path(make_url("sqlite:///file:present.db"))) == (
        "file:present.db"
    )
    assert _sqlite_file_path(
        make_url("sqlite:///file:/tmp/p.db?uri=true")
    ).as_posix() == ("/tmp/p.db")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("us (except alaska), canada", "us (), canada"),
        ("us (a, except alaska), canada", "us (a), canada"),
        ("us (a (b) except c (d)), x", "us (a (b)), x"),
        ("us (x), excluding nigeria", "us (x), "),
        ("(except", "("),
        ("( (a except b)", "( (a)"),
    ],
)
def test_strip_exclusions_parity(text, expected):
    assert strip_exclusions(text) == expected


def test_unclosed_exclusions_are_linear(monkeypatch):
    from tests.unit.linear_helpers import assert_linear

    for n in (4000, 8000):
        for text in ("(" + "except " * n, "(" + "a except " * n):
            assert_linear(monkeypatch, lambda: strip_exclusions(text), len(text))
