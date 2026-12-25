"""Regression tests for dogfood round 14 findings."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import Base, Job, JobStatus, Platform
from job_agent.db.session import get_engine, get_session, init_db, reset_engine
from job_agent.utils.filenames import document_stem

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
