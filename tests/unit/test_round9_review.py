"""Review follow-ups: failed-run outcome, queue scoping, undo binding, probes."""

from __future__ import annotations

import json
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from sqlalchemy.engine import make_url

import job_agent.main as main_mod
from job_agent.config import DiscoveryConfig, Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base, Job, JobStatus, Platform
from job_agent.db.repository import JobRepository
from job_agent.db.session import (
    _sqlite_file_path,
    get_engine,
    get_session,
    init_db,
    reset_engine,
    schema_needs_migration,
)
from job_agent.orchestrator import pipeline
from job_agent.orchestrator.pipeline import run_outcome
from job_agent.orchestrator.pipeline_steps import reapply_filters
from job_agent.utils.job_text import detect_regions, strip_exclusions


# ---- (A) failed vs empty ----------------------------------------------------
def test_run_outcome_nothing_searched_is_failed():
    stats = {"failed_platforms": ["linkedin"], "searched_platforms": 0, "notes": []}
    status, msg = run_outcome(stats)
    assert status == "failed" and "No platforms searched" in msg


def test_run_outcome_partial_progress_stays_completed():
    stats = {
        "failed_platforms": ["linkedin"],
        "searched_platforms": 1,
        "notes": ["linkedin: login failed (x)"],
    }
    assert run_outcome(stats)[0] == "completed"
    assert run_outcome({"failed_platforms": [], "searched_platforms": 1})[0] == (
        "completed"
    )


def _wire(monkeypatch):
    monkeypatch.setattr(
        pipeline, "load_profile", lambda p: {"name": "me", "search": {}}
    )
    monkeypatch.setattr(pipeline, "get_session", lambda s: MagicMock())
    repos = {}
    for name in (
        "JobRepository",
        "MatchResultRepository",
        "ApplicationRepository",
        "AIClient",
        "JobMatcher",
        "ResumeTailor",
        "CoverLetterGenerator",
    ):
        repos[name] = MagicMock()
        monkeypatch.setattr(pipeline, name, repos[name])
    monkeypatch.setattr(pipeline, "build_candidate_summary", lambda p: "")
    monkeypatch.setattr(pipeline, "reapply_filters", lambda *a, **k: {"skipped": 0})
    monkeypatch.setattr(pipeline, "repair_duplicated_text", lambda *a, **k: {})
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: MagicMock())
    return repos


def _ok_platform(monkeypatch):
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: nullcontext(MagicMock())
    )
    monkeypatch.setattr(pipeline, "_login_driver", lambda *a, **k: True)
    monkeypatch.setattr(pipeline, "_discover_postings", lambda *a, **k: [])


def test_single_platform_login_failure_is_failed_run(settings, monkeypatch):
    _wire(monkeypatch)

    def bad_login(*a, **k):
        raise RuntimeError("nope")

    monkeypatch.setattr(pipeline, "_login_driver", bad_login)
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: nullcontext(MagicMock())
    )
    stats = pipeline.run_pipeline(settings, "p.yaml", "linkedin")
    assert stats["failed_platforms"] == ["linkedin"]
    assert stats["searched_platforms"] == 0
    assert run_outcome(stats)[0] == "failed"


def test_successful_platform_counts_as_searched(settings, monkeypatch):
    _wire(monkeypatch)
    _ok_platform(monkeypatch)
    monkeypatch.setattr(pipeline, "_process_approved_queue", lambda **k: {})
    stats = pipeline.run_pipeline(settings, "p.yaml", "linkedin")
    assert stats["searched_platforms"] == 1
    assert run_outcome(stats)[0] == "completed"


def test_cli_once_exits_nonzero_when_nothing_searched(monkeypatch, settings):
    stats = {"failed_platforms": ["linkedin"], "searched_platforms": 0, "notes": []}
    import job_agent.orchestrator.engine as engine

    monkeypatch.setattr(
        engine.OrchestratorEngine, "run_once", lambda self, *a, **k: stats
    )
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    monkeypatch.setattr(main_mod, "init_db", lambda s: None)
    res = CliRunner().invoke(
        main_mod.cli, ["run", "-p", "x.yaml", "--platform", "linkedin", "--once"]
    )
    assert res.exit_code != 0
    assert "No platforms searched" in res.output


# ---- (B)/(D) queue scoping and outcome --------------------------------------
def test_queue_skipped_for_failed_platform(settings, monkeypatch):
    repos = _wire(monkeypatch)
    queue = MagicMock(return_value={})
    monkeypatch.setattr(pipeline, "_process_approved_queue", queue)

    def no_browser(*a, **k):
        raise RuntimeError("chrome not running")

    monkeypatch.setattr(pipeline, "_open_browser", no_browser)
    pipeline.run_pipeline(settings, "p.yaml", "linkedin")
    repos["JobRepository"].return_value.list_by_status.assert_not_called()
    queue.assert_not_called()


def test_queue_limited_to_requested_platform_and_profile(settings, monkeypatch):
    repos = _wire(monkeypatch)
    _ok_platform(monkeypatch)
    monkeypatch.setattr(pipeline, "_process_approved_queue", MagicMock(return_value={}))
    pipeline.run_pipeline(settings, "p.yaml", "linkedin")
    kwargs = repos["JobRepository"].return_value.list_by_status.call_args.kwargs
    assert kwargs["platforms"] == [Platform.LINKEDIN]
    assert kwargs["profile_name"] == "p"


def test_queue_failure_is_reported_not_marked_done(settings, monkeypatch):
    repos = _wire(monkeypatch)
    repos["JobRepository"].return_value.list_by_status.return_value = [
        MagicMock(platform=Platform.LINKEDIN)
    ]
    _ok_platform(monkeypatch)
    monkeypatch.setattr(
        pipeline, "_process_approved_queue", lambda **k: {"linkedin": "login failed"}
    )
    seen = []
    stats = pipeline.run_pipeline(
        settings, "p.yaml", "linkedin", on_progress=seen.append
    )
    assert any("approved jobs not applied" in n for n in stats["notes"])
    assert seen[-1]["platforms"]["linkedin"].startswith(
        "done (approved jobs not applied"
    )
    assert any("approved jobs not applied" in w for w in seen[-1]["warnings"])


def test_failure_reason_is_single_bounded_line():
    r = pipeline._failure_reason(RuntimeError("Timeout\ncall log: typed secret"))
    assert r == "Timeout"
    assert len(pipeline._failure_reason(RuntimeError("x" * 500))) == 200
    assert pipeline._failure_reason(RuntimeError("")) == "RuntimeError"


def test_repository_filters_approved_by_platform_and_profile(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'q.db'}",
        flask_secret_key="t",
    )
    Base.metadata.create_all(get_engine(settings))
    s = get_session(settings)
    for i, (plat, prof) in enumerate(
        [
            (Platform.LINKEDIN, "me"),
            (Platform.INDEED, "me"),
            (Platform.LINKEDIN, "other"),
            (Platform.LINKEDIN, ""),
        ]
    ):
        s.add(
            Job(
                external_id=f"j{i}",
                platform=plat,
                title="t",
                company="c",
                status=JobStatus.APPROVED,
                profile_name=prof,
            )
        )
    s.commit()
    got = JobRepository(s).list_by_status(
        JobStatus.APPROVED, platforms=[Platform.LINKEDIN], profile_name="me"
    )
    assert [(j.platform, j.profile_name) for j in got] == [(Platform.LINKEDIN, "me")]
    s.close()
    reset_engine()


# ---- (E) undo bound to the transition ---------------------------------------
def test_retried_undo_cannot_undo_a_later_automatic_skip():
    reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="k",
        database_url="sqlite:///:memory:",
        flask_secret_key="t",
    )
    Base.metadata.create_all(get_engine(settings))
    s = get_session(settings)
    job = Job(
        external_id="u1",
        platform=Platform.LINKEDIN,
        title="Backend Engineer",
        company="Co",
        location="Indore, India",
        status=JobStatus.MATCHED,
        profile_name="me",
    )
    s.add(job)
    s.commit()
    jid = job.id
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        resp = c.post(f"/feed/{jid}/skip")
        undo = json.loads(resp.headers["HX-Trigger"])["toast"]["undo"]
        form = {"status": undo["status"], "from": undo["from"], "token": undo["token"]}
        assert c.post(undo["url"], data=form).status_code == 200  # response "lost"
        s.expire_all()
        assert s.get(Job, jid).status == JobStatus.MATCHED
        # the automatic refilter now skips the restored row
        prof = {"name": "me", "search": {"country": "United States"}}
        assert (
            reapply_filters(s, prof, DiscoveryConfig(), profile_id="me", apply=True)[
                "skipped"
            ]
            == 1
        )
        # the retried Undo must not undo the policy decision
        assert c.post(undo["url"], data=form).status_code == 409
        s.expire_all()
        assert s.get(Job, jid).status == JobStatus.SKIPPED
        # and an Undo without a token is rejected outright
        bad = {k: v for k, v in form.items() if k != "token"}
        assert c.post(undo["url"], data=bad).status_code == 400
    s.close()
    reset_engine()


# ---- (C) unassigned rows ----------------------------------------------------
def _mk(i, profile_name):
    return Job(
        external_id=f"c{i}",
        platform=Platform.LINKEDIN,
        title="Backend Engineer",
        company=f"Co{i}",
        location="Indore, India",
        status=JobStatus.MATCHED,
        profile_name=profile_name,
    )


@pytest.fixture
def db(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'c.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s, settings, tmp_path
    s.close()
    reset_engine()


_PROFILE = {"name": "me", "search": {"country": "United States"}}


def test_unassigned_rows_untouched_by_default(db):
    s, _, _ = db
    unassigned = _mk(1, "")
    s.add(unassigned)
    s.commit()
    out = reapply_filters(s, _PROFILE, DiscoveryConfig(), profile_id="me", apply=True)
    assert out == {"checked": 0, "skipped": 0}
    assert unassigned.status == JobStatus.MATCHED
    nameless = {"search": _PROFILE["search"]}  # cannot claim them either
    assert (
        reapply_filters(s, nameless, DiscoveryConfig(), profile_id="", apply=True)[
            "checked"
        ]
        == 0
    )
    assert unassigned.status == JobStatus.MATCHED


def test_unassigned_rows_need_explicit_flag(db):
    s, _, _ = db
    unassigned, other = _mk(1, ""), _mk(2, "other")
    s.add_all([unassigned, other])
    s.commit()
    out = reapply_filters(
        s,
        _PROFILE,
        DiscoveryConfig(),
        profile_id="me",
        apply=True,
        include_unassigned=True,
    )
    assert out["skipped"] == 1
    assert unassigned.status == JobStatus.SKIPPED
    assert other.status == JobStatus.MATCHED


def test_cli_unassigned_requires_flag(db, monkeypatch):
    s, settings, tmp = db
    s.add(_mk(1, ""))
    s.commit()
    prof = tmp / "p.yaml"
    prof.write_text("name: me\nsearch:\n  country: United States\n")
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    runner = CliRunner()
    res = runner.invoke(main_mod.cli, ["reapply-filters", "-p", str(prof)])
    assert "skipped 0" in res.output
    res = runner.invoke(
        main_mod.cli, ["reapply-filters", "-p", str(prof), "--include-unassigned"]
    )
    assert "skipped 1" in res.output


# ---- (F) SQLite URI filenames -----------------------------------------------
def test_sqlite_uri_filename_existing_db_is_inspected(tmp_path):
    reset_engine()
    db = tmp_path / "existing.db"
    plain = Settings(
        _env_file=None, database_url=f"sqlite:///{db}", flask_secret_key="t"
    )
    init_db(plain)
    reset_engine()
    uri = Settings(
        _env_file=None,
        database_url=f"sqlite:///file:{db}?mode=ro&uri=true",
        flask_secret_key="t",
    )
    assert _sqlite_file_path(make_url(uri.database_url)) == db
    assert schema_needs_migration(uri) is False
    reset_engine()


def test_sqlite_uri_filename_missing_db_is_not_created(tmp_path):
    reset_engine()
    db = tmp_path / "gone.db"
    uri = Settings(
        _env_file=None,
        database_url=f"sqlite:///file:{db}?mode=ro&uri=true",
        flask_secret_key="t",
    )
    assert schema_needs_migration(uri) is True
    assert not db.exists()
    reset_engine()


@pytest.mark.parametrize("flag", ["true", "TRUE", "yes", "on", "y", "t", "1"])
def test_sqlite_uri_flag_accepts_sqlalchemy_truthy_spellings(flag):
    url = make_url(f"sqlite:///file:/tmp/x.db?uri={flag}")
    assert _sqlite_file_path(url) == Path("/tmp/x.db")


@pytest.mark.parametrize("flag", ["false", "no", "off", "0", ""])
def test_sqlite_uri_flag_off_keeps_literal_filename(flag):
    url = make_url(f"sqlite:///file:/tmp/x.db?uri={flag}")
    assert str(_sqlite_file_path(url)) == "file:/tmp/x.db"


def test_sqlite_uri_yes_existing_db_is_inspected(tmp_path):
    reset_engine()
    db = tmp_path / "present.db"
    init_db(
        Settings(_env_file=None, database_url=f"sqlite:///{db}", flask_secret_key="t")
    )
    reset_engine()
    uri = Settings(
        _env_file=None,
        database_url=f"sqlite:///file:{db}?mode=ro&uri=yes",
        flask_secret_key="t",
    )
    assert schema_needs_migration(uri) is False
    reset_engine()


def test_sqlite_path_helper_cases():
    assert _sqlite_file_path(make_url("sqlite://")) is None
    assert _sqlite_file_path(make_url("sqlite:///:memory:")) is None
    assert (
        _sqlite_file_path(make_url("sqlite:///file::memory:?cache=shared&uri=true"))
        is None
    )
    assert str(_sqlite_file_path(make_url("sqlite:////tmp/a.db"))) == "/tmp/a.db"


# ---- (G) quadratic regex ----------------------------------------------------
def test_paren_exclusion_regex_is_linear_on_whitespace(monkeypatch):
    from tests.unit.linear_helpers import assert_linear

    text = "(" + " " * 16000 + ")"
    assert strip_exclusions(text) == text
    assert detect_regions(text) == []
    assert_linear(monkeypatch, lambda: strip_exclusions(text), len(text))


def test_nested_exclusion_in_retained_prefix_keeps_later_regions():
    text = "us (canada (except quebec), except alaska), europe"
    assert detect_regions(text) == ["US", "Canada", "Europe"]


def test_nested_exclusion_cleanup_is_linear(monkeypatch):
    from tests.unit.linear_helpers import assert_linear

    text = "(" + "a (except b), " * 20000 + "except c)"
    assert_linear(monkeypatch, lambda: strip_exclusions(text), len(text))


@pytest.mark.parametrize(
    "low,expected",
    [
        ("us (except alaska), canada", "us (), canada"),
        ("us (, ; except alaska)", "us ()"),
        ("remote (us, excluding texas)", "remote (us)"),
        ("worldwide excluding nigeria", "worldwide "),
        ("us (canada (except quebec))", "us (canada ())"),
        (
            "us (canada (except quebec), except alaska), europe",
            "us (canada ()), europe",
        ),
    ],
)
def test_paren_exclusion_results_unchanged(low, expected):
    assert strip_exclusions(low) == expected
