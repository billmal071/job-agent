"""API drivers must be closed when the pipeline raises mid-run."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from job_agent.orchestrator import pipeline


def test_discover_jobs_closes_api_driver_on_error(settings, monkeypatch):
    driver = MagicMock()
    driver.search_jobs.side_effect = RuntimeError("boom")
    monkeypatch.setattr(pipeline, "get_session", lambda s: MagicMock())
    monkeypatch.setattr(pipeline, "JobRepository", MagicMock())
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: driver)

    with pytest.raises(RuntimeError, match="boom"):
        pipeline.discover_jobs(settings, "remotive", "python")

    driver.close.assert_called_once()


def test_run_pipeline_closes_api_driver_on_error(settings, monkeypatch):
    driver = MagicMock()
    monkeypatch.setattr(pipeline, "load_profile", lambda p: {"search": {}})
    monkeypatch.setattr(pipeline, "get_session", lambda s: MagicMock())
    for name in (
        "JobRepository",
        "MatchResultRepository",
        "ApplicationRepository",
        "AIClient",
        "JobMatcher",
        "ResumeTailor",
        "CoverLetterGenerator",
    ):
        monkeypatch.setattr(pipeline, name, MagicMock())
    monkeypatch.setattr(pipeline, "build_candidate_summary", lambda p: "")
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: driver)

    def boom(*a, **k):
        raise RuntimeError("discovery exploded")

    monkeypatch.setattr(pipeline, "_discover_postings", boom)

    with pytest.raises(RuntimeError, match="discovery exploded"):
        pipeline.run_pipeline(settings, "profile.yaml", "remotive")

    driver.close.assert_called_once()


def test_run_pipeline_login_failure_does_not_abort_run(settings, monkeypatch):
    """A platform whose login raises is skipped with a note; the run goes on."""
    driver = MagicMock()
    monkeypatch.setattr(pipeline, "load_profile", lambda p: {"search": {}})
    monkeypatch.setattr(pipeline, "get_session", lambda s: MagicMock())
    for name in (
        "JobRepository",
        "MatchResultRepository",
        "ApplicationRepository",
        "AIClient",
        "JobMatcher",
        "ResumeTailor",
        "CoverLetterGenerator",
    ):
        monkeypatch.setattr(pipeline, name, MagicMock())
    monkeypatch.setattr(pipeline, "build_candidate_summary", lambda p: "")
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: driver)

    def bad_login(*a, **k):
        raise RuntimeError("LinkedIn login failed. Check credentials.")

    monkeypatch.setattr(pipeline, "_login_driver", bad_login)

    stats = pipeline.run_pipeline(settings, "profile.yaml", "remotive")

    assert any("login failed" in n for n in stats["notes"])
    driver.close.assert_called_once()


def test_run_pipeline_browser_failure_does_not_abort_run(settings, monkeypatch):
    """A platform whose browser cannot start (e.g. no CDP Chrome) is skipped."""
    monkeypatch.setattr(pipeline, "load_profile", lambda p: {"search": {}})
    monkeypatch.setattr(pipeline, "get_session", lambda s: MagicMock())
    for name in (
        "JobRepository",
        "MatchResultRepository",
        "ApplicationRepository",
        "AIClient",
        "JobMatcher",
        "ResumeTailor",
        "CoverLetterGenerator",
    ):
        monkeypatch.setattr(pipeline, name, MagicMock())
    monkeypatch.setattr(pipeline, "build_candidate_summary", lambda p: "")

    def no_browser(*a, **k):
        raise RuntimeError("Cannot connect to Chrome at http://localhost:9222.\nmore")

    monkeypatch.setattr(pipeline, "_open_browser", no_browser)

    stats = pipeline.run_pipeline(settings, "profile.yaml", "indeed")

    assert any("browser unavailable" in n for n in stats["notes"])
