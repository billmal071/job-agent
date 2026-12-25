"""Regression tests for dogfood round 14 findings."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.dashboard.routes import actions
from job_agent.db.models import Base, Job, JobStatus, Platform
from job_agent.db.session import get_engine, get_session, init_db, reset_engine
from job_agent.orchestrator import pipeline
from job_agent.utils.filenames import document_stem
from tests.unit.test_profile_ids import _job, _patch_apply_env, _profiles

A = JobStatus.APPROVED


@pytest.fixture
def db(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'a.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s, settings, tmp_path
    s.close()
    reset_engine()


# ---- Apply Approved says why nothing was applied --------------------------


def _render(stats):
    return actions._render_status(
        {
            "task_id": "t",
            "name": "Apply Approved",
            "status": "completed",
            "result": stats,
        }
    )


def test_apply_approved_without_saved_login_reports_the_platform(db, monkeypatch):
    s, settings, tmp_path = db
    path = str(_profiles(tmp_path / "pr", alice="name: Dev\n") / "alice.yaml")
    calls = _patch_apply_env(monkeypatch, creds=False)
    s.add_all([_job(1, "alice", A), _job(2, "alice", A)])
    s.commit()

    stats = pipeline.apply_approved(settings, path)

    assert calls == []
    assert stats["applied"] == stats["failed"] == 0
    assert stats["notes"] == [
        "linkedin: 2 approved jobs not applied (no saved login; add it in Settings)"
    ]
    html = _render(stats)
    assert "alert-warning" in html and "alert-success" not in html
    assert "no saved login" in html and "notes:" not in html


def test_apply_approved_login_failure_is_reported_not_a_silent_success(db, monkeypatch):
    s, settings, tmp_path = db
    path = str(_profiles(tmp_path / "pr", alice="name: Dev\n") / "alice.yaml")
    _patch_apply_env(monkeypatch, login_error=RuntimeError("captcha wall\ncall log"))
    s.add(_job(1, "alice", A))
    s.commit()

    stats = pipeline.apply_approved(settings, path)

    assert stats["notes"] == ["linkedin: 1 approved job not applied (captcha wall)"]
    assert "alert-warning" in _render(stats)


def test_apply_approved_cleanup_failure_after_all_jobs_is_not_a_warning(
    db, monkeypatch
):
    s, settings, tmp_path = db
    path = str(_profiles(tmp_path / "pr", alice="name: Dev\n") / "alice.yaml")
    calls = _patch_apply_env(monkeypatch)
    real_driver = pipeline.get_platform_driver(None)

    def close():
        raise RuntimeError("browser already closed")

    real_driver.close = close
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: real_driver)
    s.add(_job(1, "alice", A))
    s.commit()

    stats = pipeline.apply_approved(settings, path)

    assert calls == ["j1"] and stats["applied"] == 1
    assert stats["notes"] == []


def test_clean_apply_approved_result_is_still_a_success():
    html = _render({"applied": 1, "failed": 0, "skipped": 0, "notes": []})
    assert "alert-success" in html and "notes" not in html


def test_cli_apply_approved_prints_warnings_and_takes_a_profile(tmp_path, monkeypatch):
    from job_agent import main

    seen = {}

    def fake(settings, profile_path=""):
        seen["profile"] = profile_path
        return {
            "applied": 0,
            "failed": 0,
            "skipped": 0,
            "other_profiles": 2,
            "notes": ["indeed: 1 approved job not applied (no saved login)"],
        }

    monkeypatch.setattr(pipeline, "apply_approved", fake)
    monkeypatch.setattr(main, "init_db", lambda s: None)
    monkeypatch.setattr(main, "load_settings", lambda *a, **k: Settings(_env_file=None))
    prof = tmp_path / "me.yaml"
    prof.write_text("name: Me\n")
    out = CliRunner().invoke(main.cli, ["apply-approved", "--profile", str(prof)])
    assert out.exit_code == 0, out.output
    assert seen["profile"] == str(prof)
    assert "Warning: indeed: 1 approved job not applied (no saved login)" in out.output
    assert "2 approved jobs belong to other profiles" in out.output

    missing = CliRunner().invoke(
        main.cli, ["apply-approved", "-p", str(tmp_path / "nope.yaml")]
    )
    assert missing.exit_code != 0 and "does not exist" in missing.output


# ---- Document file names ---------------------------------------------------


def test_document_stem_keeps_ordinary_names_and_strips_separators():
    assert document_stem("Acme Corp", "123") == "Acme_Corp_123"  # unchanged
    assert document_stem("Home Depot / THD", "a5d5") == "Home_Depot___THD_a5d5"
    assert "/" not in document_stem("../../etc", "x")
    assert "\\" not in document_stem("A\\B", "x")
    assert not document_stem("..", "").startswith(".")
    assert len(document_stem("x" * 100, "y")) <= 60


def test_tailored_resume_for_company_with_slash_is_written(tmp_path):
    from job_agent.ai.resume_tailor import ResumeTailor
    from job_agent.platforms.base import JobPosting

    tailor = ResumeTailor(SimpleNamespace(), Settings(_env_file=None))
    tailor.tailor = lambda job, skills: "# Name"
    written = {}
    tailor.generate_pdf = lambda md, path: written.setdefault("path", path)
    posting = JobPosting(
        external_id="a5d5",
        platform=Platform.INDEED,
        title="Dev",
        company="Home Depot / THD",
        location="",
        description="",
        url="https://example.com",
    )
    path = tailor.tailor_and_save(posting, [], output_dir=str(tmp_path))
    assert path == str(tmp_path / "Home_Depot___THD_a5d5.pdf")


def test_cover_letter_for_company_with_slash_stays_in_its_directory(tmp_path):
    from job_agent.ai.cover_letter import CoverLetterGenerator
    from job_agent.platforms.base import JobPosting

    gen = CoverLetterGenerator(SimpleNamespace(), Settings(_env_file=None))
    gen.generate = lambda *a, **k: "Dear team"
    posting = JobPosting(
        external_id="x1",
        platform=Platform.INDEED,
        title="Dev",
        company="A/B",
        location="",
        description="",
        url="https://example.com",
    )
    path = gen.generate_and_save(posting, "", [], output_dir=str(tmp_path))
    assert path == str(tmp_path / "A_B_x1.txt")
    assert [p.name for p in tmp_path.iterdir()] == ["A_B_x1.txt"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    reset_engine()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    settings = Settings(
        _env_file=None,
        anthropic_api_key="k",
        database_url="sqlite:///:memory:",
        flask_secret_key="t",
    )
    Base.metadata.create_all(get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    reset_engine()


def test_resume_preview_works_for_company_with_slash(client, monkeypatch):
    import job_agent.ai.resume_tailor as rt

    c, settings = client
    import job_agent.ai.client as ai_client

    monkeypatch.setattr(ai_client, "AIClient", lambda *a, **k: object())
    monkeypatch.setattr(rt.ResumeTailor, "tailor", lambda self, job, skills: "# Me")
    session = get_session(settings)
    job = Job(
        external_id="a5d5",
        platform=Platform.INDEED,
        title="Dev",
        company="Home Depot / THD",
        url="https://example.com",
        status=JobStatus.QUEUED,
    )
    session.add(job)
    session.commit()
    jid = job.id
    session.close()

    resp = c.post(f"/jobs/{jid}/preview-resume")
    assert resp.status_code == 200, resp.data[:300]
    assert (settings.data_dir / "resumes" / "Home_Depot___THD_a5d5.md").exists()


# ---- Settings uses the dashboard's profile directory -----------------------


def test_settings_lists_profiles_from_the_dashboard_directory(
    client, tmp_path, monkeypatch
):
    c, _ = client
    profiles = _profiles(tmp_path / "proj", alice="name: A\n", example="name: E\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    monkeypatch.chdir(tmp_path)  # cwd has no config/profiles
    html = c.get("/settings/").data.decode()
    seg = html[html.index("Existing Profiles") :][:600]
    assert "alice" in seg and "example" not in seg


def _upload(c, name):
    return c.post(
        "/settings/generate-profile",
        data={
            "cv_file": (io.BytesIO(b"%PDF-1.4"), "cv.pdf"),
            "profile_name": name,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_generate_profile_never_overwrites_an_existing_profile(
    client, tmp_path, monkeypatch
):
    import job_agent.ai.client as ai_client
    from job_agent.dashboard.routes import settings_page

    c, _ = client
    profiles = _profiles(tmp_path / "proj", alice="name: Mine\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    monkeypatch.setattr(settings_page, "_extract_text_from_pdf", lambda b: "cv text")
    called = []

    class FakeAI:
        def __init__(self, *a, **k):
            pass

        def complete(self, **k):
            called.append(1)
            return "name: Generated\n"

    monkeypatch.setattr(ai_client, "AIClient", FakeAI)
    monkeypatch.chdir(tmp_path)

    resp = _upload(c, "alice")
    assert "already exists" in resp.data.decode()
    assert called == []  # refused before spending an AI call
    assert (profiles / "alice.yaml").read_text() == "name: Mine\n"

    # A failed save leaves no profile behind, so the same name can be retried.
    real_write = settings_page.Path.write_bytes
    fail = {"on": True}

    def flaky(self, data):
        if fail["on"]:
            raise OSError("disk full")
        return real_write(self, data)

    monkeypatch.setattr(settings_page.Path, "write_bytes", flaky)
    resp = _upload(c, "carol")
    assert "AI generation failed" in resp.data.decode()
    assert not (profiles / "carol.yaml").exists()
    fail["on"] = False

    resp = _upload(c, "bob")
    assert (profiles / "bob.yaml").read_text() == "name: Generated"
    assert not (tmp_path / "config" / "profiles" / "bob.yaml").exists()


# ---- API-source label ------------------------------------------------------


def test_queued_api_job_label_does_not_claim_it_was_opened():
    from job_agent.dashboard.formatting import status_tag

    job = SimpleNamespace(status=JobStatus.QUEUED, platform=Platform.GREENHOUSE)
    assert status_tag(job, "review") == "Manual apply"


# ---- search hint -----------------------------------------------------------


def test_search_board_source_without_companies_explains_the_empty_result(
    monkeypatch,
):
    from job_agent import main

    monkeypatch.setattr(main, "init_db", lambda s: None)
    monkeypatch.setattr(main, "load_settings", lambda *a, **k: Settings(_env_file=None))
    monkeypatch.setattr(pipeline, "discover_jobs", lambda **k: [])
    out = CliRunner().invoke(main.cli, ["search", "-P", "greenhouse", "-q", "python"])
    assert out.exit_code == 0, out.output
    assert "no greenhouse company boards are configured" in out.output
    assert "platforms.greenhouse.companies" in out.output

    out = CliRunner().invoke(main.cli, ["search", "-P", "remotive", "-q", "python"])
    assert "Hint" not in out.output
