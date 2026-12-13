"""Display helpers: titles, rationale, durations, status tag, analytics buckets."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from job_agent.dashboard.formatting import (
    clean_title,
    duration_label,
    humanize_seconds,
    reason_parts,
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
