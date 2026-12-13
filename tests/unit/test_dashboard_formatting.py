"""Display helpers: titles, rationale, durations, status tag, analytics buckets."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from job_agent.dashboard.formatting import (
    clean_title,
    duration_label,
    humanize_seconds,
    reason_parts,
    run_reason,
    truncate_reason,
    status_tag,
)


def test_clean_title_collapses_double_scrape():
    assert (
        clean_title("Full-Stack Engineer (Remote) Full-Stack Engineer (Remote)")
        == "Full-Stack Engineer (Remote)"
    )
    assert clean_title("Software Engineer, Growth") == "Software Engineer, Growth"
    assert clean_title(None) == ""


def test_reason_parts_strips_boilerplate_and_finds_caveat():
    r = reason_parts(
        "The candidate's skill set aligns closely with the job's tech stack. "
        "Gaps include AI/ML integration, but overall fit is strong."
    )
    assert r["lead"].startswith("Skill set aligns closely")
    assert "candidate" not in r["lead"].lower()
    assert r["caveat"].startswith("AI/ML integration")


def test_reason_parts_trailing_but_clause_and_empty():
    r = reason_parts("Strong Python match, but lacks Kubernetes experience.")
    assert r["lead"] == "Strong Python match"
    assert r["caveat"] == "Lacks Kubernetes experience"
    assert reason_parts("") == {"lead": "", "caveat": ""}


def test_humanize_seconds():
    assert humanize_seconds(45) == "45s"
    assert humanize_seconds(52 * 60 + 30) == "52m 30s"
    assert humanize_seconds(2 * 3600 + 38 * 60) == "2h 38m"
    assert humanize_seconds(3 * 86400) == "3d"


def _run(status, started, finished, msg=""):
    return SimpleNamespace(
        status=SimpleNamespace(value=status),
        started_at=started,
        finished_at=finished,
        error_message=msg,
    )


def test_duration_hidden_for_interrupted_and_running_runs():
    t0 = datetime(2026, 7, 1, 10, 0)
    assert duration_label(_run("completed", t0, t0 + timedelta(minutes=7))) == "7m"
    interrupted = _run(
        "failed", t0, t0 + timedelta(hours=3510), "Interrupted: process stopped"
    )
    assert duration_label(interrupted) == ""
    assert duration_label(_run("running", t0, None)) == ""
    assert duration_label(_run("completed", t0, t0 - timedelta(seconds=5))) == ""


def test_status_tag_hides_what_the_filter_already_says():
    job = SimpleNamespace(status=SimpleNamespace(value="queued"))
    assert status_tag(job, "queued") == ""
    assert status_tag(job, "review") == ""
    approved = SimpleNamespace(status=SimpleNamespace(value="approved"))
    assert status_tag(approved, "queued") == "approved"
    auto = SimpleNamespace(status=SimpleNamespace(value="auto_approved"))
    assert status_tag(auto, "all") == "auto approved"


def test_run_reason_for_failed_and_completed_with_errors():
    t = datetime(2026, 7, 1)
    assert run_reason(_run("failed", t, t, "AI provider unavailable: 3/3")) == (
        "AI provider unavailable: 3/3"
    )
    assert run_reason(_run("failed", t, t, "Interrupted: stopped")) == ""
    assert (
        run_reason(_run("completed", t, t, "Completed with 2 errors; groq 401"))
        == "groq 401"
    )
    assert run_reason(_run("completed", t, t, "Completed with 2 errors")) == ""
    assert run_reason(_run("completed", t, t, "")) == ""
    assert len(truncate_reason("x" * 300)) == 90
    assert truncate_reason("short  text") == "short text"


def test_runs_list_shows_reason_inline_with_tooltip(tmp_path):
    from job_agent.config import Settings
    from job_agent.dashboard.app import create_app
    from job_agent.db.models import AgentRun, Base, RunStatus
    from job_agent.db.session import get_engine, get_session, reset_engine

    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'r.db'}",
        flask_secret_key="t",
    )
    Base.metadata.create_all(get_engine(settings))
    s = get_session(settings)
    long_msg = "AI provider unavailable: 5/5 calls failed; " + "detail " * 30
    s.add(AgentRun(status=RunStatus.FAILED, error_message=long_msg))
    s.add(
        AgentRun(
            status=RunStatus.COMPLETED,
            error_message="Completed with 1 error; AI provider groq unavailable (401)",
        )
    )
    s.commit()
    s.close()
    app = create_app(settings)
    app.config["TESTING"] = True
    body = app.test_client().get("/runs/").get_data(as_text=True)
    reset_engine()
    assert 'class="run-reason dim" title="AI provider unavailable: 5/5' in body
    assert "\u2026</div>" in body or "…</div>" in body  # truncated inline
    assert "AI provider groq unavailable (401)</div>" in body
