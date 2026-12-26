"""Round 15 dogfooding: run history for every run type, alerts, retry rows."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import (
    AgentRun,
    Application,
    ApplicationStatus,
    Base,
    Job,
    JobStatus,
    MatchResult,
    Platform,
    RunStatus,
)
from job_agent.db.session import get_engine, get_session, reset_engine


@pytest.fixture
def settings():
    reset_engine()
    s = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(s))
    yield s
    reset_engine()


@pytest.fixture
def client(settings):
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _add_run(settings, **kw) -> int:
    s = get_session(settings)
    run = AgentRun(status=RunStatus.COMPLETED, platform="all", **kw)
    s.add(run)
    s.commit()
    rid = run.id
    s.close()
    return rid


def _add_job(settings, status=JobStatus.APPLY_FAILED, title="Role", **kw) -> int:
    s = get_session(settings)
    job = Job(
        external_id=kw.pop("ext", "x1"),
        platform=kw.pop("platform", Platform.LINKEDIN),
        title=title,
        company="Co",
        url="https://example.com/x1",
        status=status,
        **kw,
    )
    s.add(job)
    s.flush()
    s.add(MatchResult(job_id=job.id, score=0.8, reasoning="ok"))
    s.commit()
    jid = job.id
    s.close()
    return jid


# ---- Runs page: type and dry-run labels ------------------------------------


def test_runs_page_labels_type_and_dry_run(client, settings):
    _add_run(settings, kind="apply_approved", dry_run=True, jobs_applied=2)
    _add_run(settings, kind="discover")
    _add_run(settings)  # legacy/default: a full pipeline run
    html = client.get("/runs/").data.decode()
    assert "Apply approved" in html
    assert "Search only" in html
    assert "Search and apply" in html
    assert html.count(">Dry run</span>") == 1


def test_runs_page_filters_by_type(client, settings):
    _add_run(settings, kind="apply_approved")
    _add_run(settings, kind="discover")
    html = client.get("/runs/?kind=apply_approved").data.decode()
    assert "1 run so far" in html
    assert 'value="apply_approved" selected' in html
    # an unknown type is ignored rather than matching nothing
    assert "2 runs so far" in client.get("/runs/?kind=bogus").data.decode()


def test_apply_approved_run_detail_shows_only_apply_counts(client, settings):
    rid = _add_run(
        settings,
        kind="apply_approved",
        jobs_applied=1,
        error_message="Completed with 1 failed application; Role at Co: closed",
    )
    html = client.get(f"/runs/{rid}").data.decode()
    assert "Apply approved" in html
    assert ">Found<" not in html and ">Queued<" not in html
    assert ">Applied<" in html
    assert "Warnings" in html and "What went wrong" not in html


def test_dry_run_detail_says_would_apply(client, settings):
    rid = _add_run(settings, kind="pipeline", dry_run=True, jobs_applied=3)
    html = client.get(f"/runs/{rid}").data.decode()
    assert "nothing was submitted" in html
    assert "Would apply" in html


def test_engine_records_kind_and_dry_run(settings):
    from job_agent.orchestrator.engine import OrchestratorEngine

    settings.agent.dry_run = True
    stats = {"discovered": 0, "matched": 0, "applied": 0, "queued": 0, "skipped": 0}
    eng = OrchestratorEngine(settings)
    with patch("job_agent.orchestrator.engine.run_pipeline", return_value=stats):
        eng.run_once("p.yaml", skip_activity_check=True)
        eng.run_once("p.yaml", skip_activity_check=True, discover_only=True)
    s = get_session(settings)
    runs = s.query(AgentRun).order_by(AgentRun.id).all()
    assert [(r.kind, r.dry_run) for r in runs] == [
        ("pipeline", True),
        ("discover", False),  # search only never submits: not a "dry run"
    ]
    s.close()


def test_old_agent_runs_table_gains_kind_and_dry_run(tmp_path):
    import sqlalchemy

    from job_agent.db.session import init_db, schema_needs_migration

    reset_engine()
    url = f"sqlite:///{tmp_path / 'old.db'}"
    eng = sqlalchemy.create_engine(url)
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.execute(sqlalchemy.text("ALTER TABLE agent_runs DROP COLUMN kind"))
        conn.execute(sqlalchemy.text("ALTER TABLE agent_runs DROP COLUMN dry_run"))
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO agent_runs (status, profile_name, platform, "
                "jobs_discovered, jobs_matched, jobs_applied, jobs_queued, "
                "jobs_skipped, error_message, started_at) VALUES "
                "('COMPLETED', '', 'all', 0, 0, 0, 0, 0, '', '2026-01-01')"
            )
        )
    eng.dispose()
    s = Settings(_env_file=None, database_url=url)
    assert schema_needs_migration(s)
    init_db(s)
    assert not schema_needs_migration(s)
    session = get_session(s)
    run = session.query(AgentRun).one()
    assert run.kind == "pipeline" and run.dry_run is False
    session.close()
    reset_engine()


# ---- Apply Approved: recorded as a run, outcome wording --------------------


def test_apply_approved_is_recorded_as_a_run(settings):
    from job_agent.orchestrator import pipeline

    with patch.object(
        pipeline,
        "_apply_approved",
        return_value={"applied": 2, "failed": 0, "skipped": 1, "notes": []},
    ):
        pipeline.apply_approved(settings, "/x/me.yaml")
    s = get_session(settings)
    run = s.query(AgentRun).one()
    assert run.kind == "apply_approved" and run.status == RunStatus.COMPLETED
    assert (run.jobs_applied, run.jobs_skipped) == (2, 1)
    assert run.profile_name == "/x/me.yaml" and run.finished_at is not None
    s.close()


def test_apply_approved_crash_is_a_failed_run(settings):
    from job_agent.orchestrator import pipeline

    with patch.object(pipeline, "_apply_approved", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            pipeline.apply_approved(settings, "")
    s = get_session(settings)
    run = s.query(AgentRun).one()
    assert run.status == RunStatus.FAILED and run.error_message == "boom"
    s.close()


def test_apply_approved_outcome_wording():
    from job_agent.orchestrator.pipeline import apply_approved_outcome

    assert apply_approved_outcome({"applied": 1, "failed": 0}) == (
        RunStatus.COMPLETED,
        "",
    )
    status, msg = apply_approved_outcome(
        {"applied": 0, "failed": 2, "failures": ["A at B: closed"]}
    )
    assert status == RunStatus.FAILED
    assert msg == "2 applications failed; A at B: closed"
    status, msg = apply_approved_outcome({"applied": 1, "failed": 1})
    assert status == RunStatus.COMPLETED
    assert msg.startswith("Completed with 1 failed application")
    status, msg = apply_approved_outcome(
        {"applied": 0, "failed": 0, "notes": ["2 jobs on Indeed not tried"]}
    )
    assert msg == "Completed with 1 warning; 2 jobs on Indeed not tried"


def test_cli_apply_approved_reports_dry_run_and_warnings(settings):
    from click.testing import CliRunner

    from job_agent import main

    stats = {
        "applied": 2,
        "failed": 0,
        "skipped": 0,
        "dry_run": True,
        "notes": ["1 job on Indeed not tried: no saved login for Indeed"],
    }
    with (
        patch.object(main, "load_settings", return_value=settings),
        patch("job_agent.orchestrator.pipeline.apply_approved", return_value=stats),
    ):
        out = CliRunner().invoke(main.cli, ["apply-approved"]).output
    assert "Dry run (nothing submitted): 2 would be applied" in out
    assert "Warning: 1 job on Indeed not tried" in out


def _status_html(result: dict) -> str:
    from job_agent.dashboard.routes.actions import _render_status

    return _render_status(
        {
            "task_id": "t",
            "status": "completed",
            "name": "Apply Approved (me)",
            "result": {"adopted": 0, "other_profiles": 0, "not_tried": 0, **result},
        }
    )


def test_apply_status_is_plain_language():
    html = _status_html({"applied": 3, "failed": 0, "skipped": 0, "notes": []})
    assert "alert-success" in html
    assert "3 applied, 0 failed, 0 skipped" in html
    assert "adopted" not in html and "not_tried" not in html


def test_apply_status_warns_when_nothing_was_tried():
    html = _status_html(
        {
            "applied": 0,
            "failed": 0,
            "skipped": 0,
            "not_tried": 2,
            "notes": ["2 jobs on Indeed not tried: no saved login for Indeed"],
        }
    )
    assert "alert-warning" in html and "no saved login for Indeed" in html


def test_apply_status_lists_failures_and_dry_run():
    html = _status_html(
        {"applied": 0, "failed": 1, "skipped": 0, "failures": ["R at C: closed"]}
    )
    assert "alert-danger" in html and "Failed: R at C: closed" in html
    html = _status_html({"applied": 2, "failed": 0, "skipped": 0, "dry_run": True})
    assert "Dry run, nothing submitted: 2 would be applied" in html


def test_apply_status_with_nothing_to_do_says_so():
    html = _status_html({"applied": 0, "failed": 0, "skipped": 0})
    assert "no approved jobs were waiting" in html


# ---- Telegram API base and bot env names -----------------------------------


def test_telegram_api_base_is_configurable():
    from job_agent.notifications.telegram_notifier import TelegramNotifier

    s = Settings(
        _env_file=None,
        telegram_bot_token="1:T",
        telegram_chat_id="9",
        telegram_api_base="http://127.0.0.1:8081/",
    )
    resp = MagicMock(status=200)
    resp.__enter__.return_value = resp
    with patch("urllib.request.urlopen", return_value=resp) as op:
        assert TelegramNotifier(s).deliver("t", "m")
    assert op.call_args[0][0].full_url == "http://127.0.0.1:8081/bot1:T/sendMessage"


def test_telegram_api_base_defaults_to_telegram():
    s = Settings(_env_file=None)
    assert s.telegram_api_url == "https://api.telegram.org"
    assert Settings(_env_file=None, telegram_api_base="").telegram_api_url == (
        "https://api.telegram.org"
    )


def test_telegram_bot_uses_api_base():
    from job_agent.bots.telegram_bot import TelegramBot

    s = Settings(_env_file=None, telegram_bot_token="1:T", telegram_api_base="http://h")
    assert TelegramBot(s)._base_url == "http://h/bot1:T"


def test_bot_tokens_read_prefixed_and_legacy_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "legacy")
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", "pk")
    s = Settings(_env_file=None)
    assert s.telegram_bot_token == "legacy" and s.discord_public_key == "pk"
    monkeypatch.setenv("JOB_AGENT_TELEGRAM_BOT_TOKEN", "new")
    assert Settings(_env_file=None).telegram_bot_token == "new"


def test_bot_setup_env_key_matching():
    from job_agent.main import _is_env_key

    assert _is_env_key("TELEGRAM_BOT_TOKEN=x", "TELEGRAM_BOT_TOKEN")
    assert _is_env_key("JOB_AGENT_TELEGRAM_BOT_TOKEN=x", "TELEGRAM_BOT_TOKEN")
    assert _is_env_key("export TELEGRAM_CHAT_ID=1", "TELEGRAM_CHAT_ID")
    assert not _is_env_key("TELEGRAM_BOT_TOKEN_OLD=x", "TELEGRAM_BOT_TOKEN")


def test_bot_setup_writes_prefixed_keys(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from job_agent import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("TELEGRAM_BOT_TOKEN=old\nOTHER=1\n")
    with patch.object(main, "load_settings", return_value=Settings(_env_file=None)):
        result = CliRunner().invoke(
            main.cli, ["bot", "setup"], input="y\n1:NEW\n42\ny\nn\n"
        )
    assert result.exit_code == 0, result.output
    env = (tmp_path / ".env").read_text().splitlines()
    assert "JOB_AGENT_TELEGRAM_BOT_TOKEN=1:NEW" in env
    assert "JOB_AGENT_TELEGRAM_CHAT_ID=42" in env
    assert "OTHER=1" in env and "TELEGRAM_BOT_TOKEN=old" not in env


# ---- Alerts ---------------------------------------------------------------


def test_single_event_alert_titles_are_singular():
    from job_agent.notifications.service import AlertCollector, JobAlert

    s = Settings(_env_file=None)
    col = AlertCollector(s)
    col.add(JobAlert("auto_applied", 1, "T", "C", "dice", "u"))
    col.add(JobAlert("queued", 2, "Q", "C", "dice", "u"))
    titles = [t for _, t, _ in col._messages()]
    assert "Application submitted: T @ C" in titles
    assert "New match to review: Q @ C" in titles


def test_failed_apply_alert_carries_the_recorded_reason(settings):
    from job_agent.orchestrator.pipeline import _recorded_failure

    jid = _add_job(settings)
    s = get_session(settings)
    s.add(
        Application(
            job_id=jid,
            status=ApplicationStatus.FAILED,
            error_message="Job closed before applying",
        )
    )
    s.commit()
    assert _recorded_failure(s, s.get(Job, jid)) == "Job closed before applying"
    assert _recorded_failure(s, MagicMock(id=99999)) == ""
    s.close()


# ---- Applications: retry rows -----------------------------------------------


def _add_app(settings, job_id, status=ApplicationStatus.FAILED, error=""):
    s = get_session(settings)
    app = Application(job_id=job_id, status=status, error_message=error)
    s.add(app)
    s.commit()
    out = (app.id, app.updated_at.isoformat())
    s.close()
    return out


def test_retry_of_deleted_job_says_so_and_offers_no_button(client, settings):
    aid, rev = _add_app(settings, 4242)  # no such job
    html = client.get("/applications/?status=job-deleted").data.decode()
    assert "(job deleted)" in html
    assert f"/applications/retry/{aid}" not in html
    resp = client.post(f"/applications/retry/{aid}", data={"rev": rev})
    assert resp.status_code == 409
    assert "was deleted" in resp.data.decode()


def test_retry_success_escapes_title_and_removes_the_button(client, settings):
    jid = _add_job(settings, title="<b>Evil</b> Role")
    aid, rev = _add_app(settings, jid)
    html = client.get("/applications/").data.decode()
    assert f'id="app-action-{aid}"' in html
    body = client.post(f"/applications/retry/{aid}", data={"rev": rev}).data.decode()
    assert "<b>Evil</b>" not in body and "&lt;b&gt;Evil&lt;/b&gt;" in body
    assert body.startswith('<div class="alert alert-success">Retried:')
    assert f'<span id="app-action-{aid}" hx-swap-oob="true"></span>' in body


def test_reopen_says_reopened(client, settings):
    jid = _add_job(settings, status=JobStatus.APPLIED)
    aid, rev = _add_app(settings, jid, status=ApplicationStatus.SUBMITTED)
    body = client.post(
        f"/applications/retry/{aid}", data={"rev": rev, "reopen": "1", "checked": "1"}
    ).data.decode()
    assert "Reopened:" in body


# ---- Feed: approving a job held by an unknown (legacy) owner ----------------


def test_approve_job_owned_by_unknown_name_points_to_migration(
    client, settings, tmp_path, monkeypatch
):
    from job_agent.dashboard.routes import actions

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "me.yaml").write_text("name: Me\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    legacy = _add_job(
        settings, status=JobStatus.QUEUED, profile_name="Old Display Name", ext="a"
    )
    other = _add_job(settings, status=JobStatus.QUEUED, profile_name="me", ext="b")
    (profiles / "other.yaml").write_text("name: Other\n")

    msg = json.loads(
        client.post(f"/feed/{legacy}/apply", data={"profile": "other.yaml"}).headers[
            "HX-Trigger"
        ]
    )["toast"]["message"]
    assert "not a profile here" in msg and "migrate-profile-names" in msg

    msg = json.loads(
        client.post(f"/feed/{other}/apply", data={"profile": "other.yaml"}).headers[
            "HX-Trigger"
        ]
    )["toast"]["message"]
    assert "owned by me: run Apply approved with that profile" in msg


# ---- External ATS: a loopback form may be plain HTTP ------------------------


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("http://127.0.0.1:8000/apply", True),
        ("http://localhost:8000/apply", True),
        ("http://[::1]:8000/apply", True),
        ("http://careers.example.com/apply", False),
        ("http://10.0.0.5/apply", False),
    ],
)
def test_plain_http_only_for_loopback_forms(url, allowed):
    from job_agent.platforms.base import JobPosting
    from job_agent.platforms.external_ats import ExternalATSApplicator

    page = MagicMock()
    page.url = url
    page.locator.return_value.all.return_value = []
    page.locator.return_value.inner_text.return_value = ""
    app = ExternalATSApplicator(page=page, answerer=None)
    job = JobPosting(
        external_id="j", platform=Platform.DICE, title="T", company="C", url=url
    )
    with (
        patch.object(app, "_detect_email_apply", return_value=None),
        patch.object(app, "_apply_generic", return_value=True),
    ):
        assert app.apply(job, resume_path="/tmp/r.pdf") is allowed


# ---- Feed labels -----------------------------------------------------------


def test_queued_api_job_is_not_labelled_opened():
    from job_agent.dashboard.formatting import status_tag

    job = MagicMock()
    job.status.value = "queued"
    job.platform.value = "greenhouse"
    assert status_tag(job, "review") == "Manual apply"


def test_profile_shown_as_file_name(client, settings):
    _add_run(settings, profile_name="/home/u/proj/config/profiles/me.yaml")
    html = client.get("/overview").data.decode()
    assert ">me.yaml</td>" in html
    rid = _add_run(settings, profile_name="config/profiles/me.yaml")
    assert ">me.yaml</span>" in client.get(f"/runs/{rid}").data.decode()


def test_overview_marks_interrupted_runs(client, settings):
    s = get_session(settings)
    s.add(
        AgentRun(
            status=RunStatus.FAILED,
            platform="all",
            error_message="Interrupted: process stopped before the run finished",
        )
    )
    s.commit()
    s.close()
    html = client.get("/overview").data.decode()
    assert "badge-amber" in html and ">interrupted</span>" in html


def test_apply_confirmation_says_dry_run(client, settings):
    _add_job(settings, status=JobStatus.APPROVED, platform=Platform.DICE)
    html = client.get("/overview").data.decode()
    assert "This submits real applications." in html
    settings.agent.dry_run = True
    html = client.get("/overview").data.decode()
    assert "Dry run is on: nothing will be submitted." in html
    assert "This submits real applications." not in html


def test_blank_telegram_api_base_falls_back_to_default():
    s = Settings(_env_file=None, telegram_api_base="   ")
    assert s.telegram_api_url == "https://api.telegram.org"


# ---- Profile skills: list or required/preferred mapping ---------------------


@pytest.mark.parametrize(
    "skills,expected",
    [
        (None, ([], [])),
        (["Python", "SQL"], (["Python", "SQL"], [])),
        ("Python", (["Python"], [])),
        ({"required": ["Go"], "preferred": ["Rust"]}, (["Go"], ["Rust"])),
        ({"required": ["Go"]}, (["Go"], [])),
        ({"preferred": None}, ([], [])),
        ([" Python ", "", 3], (["Python", "3"], [])),
    ],
)
def test_profile_skills_accepts_both_shapes(skills, expected):
    from job_agent.config import profile_skills

    profile = {} if skills is None else {"skills": skills}
    assert profile_skills(profile) == expected


@pytest.mark.parametrize(
    "skills,needle",
    [
        (5, "not int"),
        ({"must": ["x"]}, "unknown key(s) must"),
        ({"required": {"a": 1}}, "'skills.required' must be a list"),
        ([{"name": "Python"}], "found dict"),
    ],
)
def test_profile_skills_rejects_other_shapes_clearly(skills, needle):
    from job_agent.config import ProfileError, profile_skills

    with pytest.raises(ProfileError) as e:
        profile_skills({"skills": skills})
    assert needle in str(e.value)


def test_load_profile_names_the_file_on_a_bad_shape(tmp_path):
    from job_agent.config import ProfileError, load_profile

    p = tmp_path / "bad.yaml"
    p.write_text("skills: 7\n")
    with pytest.raises(ProfileError, match=r"^bad.yaml: Profile 'skills'"):
        load_profile(p)
    p.write_text("- just\n- a list\n")
    with pytest.raises(ProfileError, match="must be a YAML mapping"):
        load_profile(p)
    p.write_text("name: X\nskills: [Python, SQL]\n")
    assert load_profile(p)["skills"] == ["Python", "SQL"]


def test_every_skills_reader_accepts_a_plain_list():
    from job_agent.ai.job_matcher import JobMatcher
    from job_agent.orchestrator.pipeline_steps import build_candidate_summary
    from job_agent.platforms.base import JobPosting

    profile = {"name": "Dev", "skills": ["Python", "SQL"]}
    assert "Required Skills: Python, SQL" in build_candidate_summary(profile)

    matcher = JobMatcher.__new__(JobMatcher)
    job = JobPosting(
        external_id="j",
        platform=Platform.DICE,
        title="T",
        company="C",
        description="We use Python",
    )
    prompt = matcher._build_prompt(job, profile)
    assert "Python" in prompt and "SQL" in prompt


def test_applicator_summary_accepts_a_plain_list():
    import inspect

    from job_agent.platforms import base_applicator

    src = inspect.getsource(base_applicator)
    assert "profile_skills(profile)" in src
    assert 'skills.get("required")' not in src


def test_apply_approved_with_list_skills_profile_does_not_crash(settings, tmp_path):
    from job_agent.orchestrator import pipeline

    p = tmp_path / "me.yaml"
    p.write_text("name: Me\nskills: [Python]\n")
    with patch.object(pipeline, "AIClient"):
        stats = pipeline.apply_approved(settings, str(p))
    assert stats["applied"] == 0 and stats["failed"] == 0


# ---- Applications: deleted-job rows get their own tab -----------------------


def test_status_tabs_count_only_rows_they_list(client, settings):
    jid = _add_job(settings)
    _add_app(settings, jid)  # failed, job exists
    for orphan in (9001, 9002):
        _add_app(settings, orphan)  # failed, job deleted
    html = client.get("/applications/").data.decode()
    assert "All (1)" in html and "Failed (1)" in html
    assert "Job deleted (2)" in html
    assert html.count("(job deleted)") == 0
    assert "2 more belong to deleted jobs" in html

    failed = client.get("/applications/?status=failed").data.decode()
    assert failed.count('id="app-row-') == 1

    deleted = client.get("/applications/?status=job-deleted").data.decode()
    assert deleted.count("(job deleted)") == 2
    assert "whose job was deleted" in deleted
    assert "/applications/retry/" not in deleted


def test_no_deleted_tab_without_orphans(client, settings):
    _add_app(settings, _add_job(settings))
    assert "Job deleted" not in client.get("/applications/").data.decode()
