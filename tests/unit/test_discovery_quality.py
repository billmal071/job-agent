"""End-to-end (fake drivers, fake AI, temp SQLite) tests for discovery quality:
shared AI budget, pre-AI skips, dedupe, run outcome and failure alert."""

from __future__ import annotations

import json
from contextlib import nullcontext
from unittest.mock import patch

import pytest
from sqlalchemy import select

from job_agent.config import (
    MatchingConfig,
    PlatformConfig,
    PlatformsConfig,
    Settings,
)
from job_agent.db.models import (
    Job,
    JobStatus,
    MatchResult,
    Platform,
    RunStatus,
    AgentRun,
)
from job_agent.db.session import get_session, init_db, reset_engine
from job_agent.orchestrator import pipeline
from job_agent.orchestrator.engine import OrchestratorEngine
from job_agent.orchestrator.pipeline import AIBudget, run_outcome
from job_agent.platforms.base import JobPosting

DESC = "We build Python backend services with SQL and REST APIs. " * 8
GOOD = json.dumps({"score": 0.8, "reasoning": "fine", "matched_skills": ["Python"]})


class FakeAI:
    """Stands in for AIClient; ``script`` maps call index -> True (ok) / False (fail)."""

    def __init__(self, script=None):
        self.call_count = 0
        self.calls = 0
        self.script = script

    def __call__(self, settings):  # used as the AIClient constructor
        return self

    def complete(self, prompt, system="", **kw):
        self.calls += 1
        ok = True if self.script is None else self.script(self.calls)
        if not ok:
            raise RuntimeError("provider down")
        self.call_count += 1
        return GOOD


class FakeDriver:
    def __init__(self, platform, postings):
        self.platform = platform
        self._postings = postings

    def search_jobs(self, **kw):
        return list(self._postings)

    def get_job_details(self, url):
        raise AssertionError("descriptions are already present")

    def close(self):
        pass


def _posting(platform, i, title="Backend Engineer", company=None, location="Remote"):
    return JobPosting(
        external_id=f"{platform.value}:{i}",
        platform=platform,
        title=title,
        company=company or f"Co{platform.value}{i}",
        location=location,
        description=DESC,
        url=f"https://x/{platform.value}/{i}",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 't.db'}",
        flask_secret_key="t",
        matching=MatchingConfig(max_ai_calls_per_run=4),
        platforms=PlatformsConfig(
            linkedin=PlatformConfig(enabled=False),
            greenhouse=PlatformConfig(enabled=True),
            lever=PlatformConfig(enabled=True),
        ),
    )
    init_db(settings)
    profile = tmp_path / "profile.yaml"
    profile.write_text(
        "name: Dev\n"
        "search:\n  keywords: ['Backend Engineer']\n  locations: ['']\n"
        "  experience_level: mid\n  country: Nigeria\n"
        "skills:\n  required: [Python]\n"
    )
    drivers: dict[str, FakeDriver] = {}
    ai = FakeAI()
    monkeypatch.setattr(pipeline, "AIClient", ai)
    monkeypatch.setattr(pipeline, "_open_browser", lambda *a, **k: nullcontext(None))
    monkeypatch.setattr(
        pipeline, "get_platform_driver", lambda plat, s, b: drivers[plat]
    )
    monkeypatch.setattr(pipeline, "_login_driver", lambda *a, **k: True)
    yield settings, str(profile), drivers, ai
    reset_engine()


def _jobs(settings):
    s = get_session(settings)
    try:
        return list(s.scalars(select(Job)).all())
    finally:
        s.close()


# -- AI budget ---------------------------------------------------------------


def test_budget_shares_fairly_and_rolls_over():
    b = AIBudget(18)
    assert b.share(3) == 6
    b.charge(2)  # first platform used only 2
    assert b.share(2) == 8  # the unused budget rolls over
    b.tripped = True
    assert b.share(1) == 0


def test_ai_budget_is_global_across_platforms(env):
    settings, profile, drivers, ai = env
    for plat in (Platform.GREENHOUSE, Platform.LEVER):
        drivers[plat.value] = FakeDriver(plat, [_posting(plat, i) for i in range(10)])
    stats = pipeline.run_pipeline(settings, profile)
    assert ai.calls == 4  # the cap is per run, not per platform
    assert stats["matched"] == 4
    matched = [j for j in _jobs(settings) if j.status != JobStatus.DISCOVERED]
    by_plat = {p: sum(1 for j in matched if j.platform == p) for p in Platform}
    assert by_plat[Platform.GREENHOUSE] == 2 and by_plat[Platform.LEVER] == 2


def test_unused_share_flows_back_to_capped_platform(env):
    settings, profile, drivers, ai = env
    settings.matching.max_ai_calls_per_run = 6
    gh, lv = Platform.GREENHOUSE, Platform.LEVER
    drivers["greenhouse"] = FakeDriver(gh, [_posting(gh, i) for i in range(10)])
    drivers["lever"] = FakeDriver(lv, [_posting(lv, 0)])
    stats = pipeline.run_pipeline(settings, profile)
    # greenhouse is capped at 3, lever uses 1; the 2 left go back to greenhouse
    assert ai.calls == 6
    assert stats["matched"] == 6
    scored = [j for j in _jobs(settings) if j.status != JobStatus.DISCOVERED]
    assert sum(1 for j in scored if j.platform == gh) == 5


# -- Skips without AI ----------------------------------------------------------


def test_seniority_and_region_skipped_before_ai(env):
    settings, profile, drivers, ai = env
    gh = Platform.GREENHOUSE
    posts = [
        _posting(gh, 1, title="Staff Backend Engineer"),
        _posting(gh, 2, title="Backend Engineer", location="Remote - US only"),
        _posting(gh, 3, title="Backend Engineer", location="Remote - Africa"),
    ]
    drivers["greenhouse"] = FakeDriver(gh, posts)
    drivers["lever"] = FakeDriver(Platform.LEVER, [])
    stats = pipeline.run_pipeline(settings, profile)
    jobs = {j.external_id: j for j in _jobs(settings)}
    assert ai.calls == 1  # only the Africa-eligible role reached the AI
    assert jobs["greenhouse:1"].status == JobStatus.SKIPPED
    assert jobs["greenhouse:1"].skip_reason == "Skipped: Staff+ role"
    assert jobs["greenhouse:2"].status == JobStatus.SKIPPED
    assert "US-only" in jobs["greenhouse:2"].skip_reason
    assert jobs["greenhouse:3"].status == JobStatus.QUEUED
    assert jobs["greenhouse:3"].region == "Africa"
    assert stats["skipped"] == 2
    s = get_session(settings)
    try:  # no fake 0.0 AI score for skipped jobs
        scored = {m.job_id for m in s.scalars(select(MatchResult))}
    finally:
        s.close()
    assert jobs["greenhouse:1"].id not in scored
    assert jobs["greenhouse:2"].id not in scored


def test_filters_can_be_disabled(env):
    settings, profile, drivers, ai = env
    settings.discovery.seniority_filter = False
    settings.discovery.region_filter = False
    gh = Platform.GREENHOUSE
    drivers["greenhouse"] = FakeDriver(
        gh,
        [
            _posting(gh, 1, title="Staff Backend Engineer"),
            _posting(gh, 2, location="Remote - US only"),
        ],
    )
    drivers["lever"] = FakeDriver(Platform.LEVER, [])
    pipeline.run_pipeline(settings, profile)
    assert ai.calls == 2


def test_prefilter_wording_for_missing_skills(env):
    settings, profile, drivers, ai = env
    gh = Platform.GREENHOUSE
    p = _posting(gh, 1)
    p.description = "We build Ruby services with Kafka and Go. " * 10
    drivers["greenhouse"] = FakeDriver(gh, [p])
    drivers["lever"] = FakeDriver(Platform.LEVER, [])
    pipeline.run_pipeline(settings, profile)
    (job,) = _jobs(settings)
    assert job.status == JobStatus.SKIPPED
    assert job.skip_reason.startswith("Skipped:")
    assert "0.0" not in job.skip_reason and ai.calls == 0


# -- Dedupe ------------------------------------------------------------------


def test_near_duplicates_dropped_within_and_across_platforms(env):
    settings, profile, drivers, ai = env
    gh, lv = Platform.GREENHOUSE, Platform.LEVER
    drivers["greenhouse"] = FakeDriver(
        gh,
        [
            _posting(gh, 1, title="Backend Engineer (m/w/d)", company="Acme"),
            _posting(gh, 2, title="Backend  Engineer (f/m/x)", company="ACME"),
        ],
    )
    drivers["lever"] = FakeDriver(
        lv, [_posting(lv, 3, title="Backend Engineer - (all genders)", company="Acme")]
    )
    stats = pipeline.run_pipeline(settings, profile)
    assert len(_jobs(settings)) == 1
    assert stats["duplicates"] == 2
    assert ai.calls == 1
    # a later run does not re-add the same posting under a new id
    drivers["greenhouse"] = FakeDriver(
        gh, [_posting(gh, 9, title="Backend Engineer m/w/d", company="Acme")]
    )
    drivers["lever"] = FakeDriver(lv, [])
    pipeline.run_pipeline(settings, profile)
    assert len(_jobs(settings)) == 1


# -- Run outcome / alerts ------------------------------------------------------


def _run_once(settings, profile):
    with patch("job_agent.notifications.notify_all") as sent:
        stats = OrchestratorEngine(settings).run_once(profile, skip_activity_check=True)
    s = get_session(settings)
    try:
        run = s.scalars(select(AgentRun).order_by(AgentRun.id.desc())).first()
        return stats, run, sent
    finally:
        s.close()


def test_run_outcome_classification():
    assert run_outcome({"errors": 0, "ai_attempts": 5})[0] == "completed"
    assert run_outcome({"errors": 0, "ai_attempts": 5})[1] == ""
    status, msg = run_outcome(
        {"errors": 3, "ai_attempts": 3, "circuit_breaker_trips": 1}
    )
    assert status == "failed"
    assert msg.startswith("AI provider unavailable: 3/3 calls failed")
    assert "circuit breaker" in msg
    status, msg = run_outcome({"errors": 2, "ai_attempts": 6})
    assert (status, msg) == ("completed", "Completed with 2 errors")
    assert run_outcome({"errors": 1, "ai_attempts": 4})[1] == "Completed with 1 error"


def test_all_ai_failures_mark_run_failed_and_alert_once(env):
    settings, profile, drivers, ai = env
    ai.script = lambda n: False
    for plat in (Platform.GREENHOUSE, Platform.LEVER):
        drivers[plat.value] = FakeDriver(plat, [_posting(plat, i) for i in range(6)])
    stats, run, sent = _run_once(settings, profile)
    assert stats["errors"] == 3 and stats["ai_attempts"] == 3
    assert stats["circuit_breaker_trips"] == 1
    assert run.status == RunStatus.FAILED
    assert run.error_message.startswith("AI provider unavailable: 3/3 calls failed")
    # breaker trip stops AI for later platforms too: no further calls
    assert ai.calls == 3
    failed = [c for c in sent.call_args_list if c.args[3] == "failed"]
    assert len(failed) == 1
    assert "AI provider unavailable" in failed[0].args[2]


def test_partial_ai_failures_complete_with_errors(env):
    settings, profile, drivers, ai = env
    ai.script = lambda n: n != 2  # second call fails, the rest succeed
    drivers["greenhouse"] = FakeDriver(
        Platform.GREENHOUSE, [_posting(Platform.GREENHOUSE, i) for i in range(3)]
    )
    drivers["lever"] = FakeDriver(Platform.LEVER, [])
    stats, run, sent = _run_once(settings, profile)
    assert stats["errors"] == 1
    assert run.status == RunStatus.COMPLETED
    assert run.error_message == "Completed with 1 error"
    assert not [c for c in sent.call_args_list if c.args[3] == "failed"]


def test_unavailable_provider_and_source_notes_reach_run_message():
    stats = {
        "errors": 0,
        "ai_attempts": 3,
        "notes": ["AI provider groq unavailable for this run (401)"],
    }
    outcome, msg = run_outcome(stats)
    assert outcome == "completed"
    assert msg.startswith("Completed with 1 warning") and "groq" in msg
    stats.update(errors=3)
    outcome, msg = run_outcome(stats)
    assert outcome == "failed" and "groq" in msg


def test_identical_job_is_not_rescored(env):
    settings, profile, drivers, ai = env
    gh, lv = Platform.GREENHOUSE, Platform.LEVER
    # Same text on two different external ids (e.g. re-posted listing).
    a = _posting(gh, 1, company="Same Co")
    b = _posting(lv, 1, company="Same Co")
    b.title, b.description, b.location = a.title, a.description, a.location
    drivers["greenhouse"] = FakeDriver(gh, [a])
    drivers["lever"] = FakeDriver(lv, [b])
    settings.discovery.dedupe = False
    stats = pipeline.run_pipeline(settings, profile)
    assert ai.calls == 1
    assert stats["matched"] == 2 and stats["cache_hits"] == 1
    s = get_session(settings)
    try:
        rows = list(s.scalars(select(MatchResult)))
    finally:
        s.close()
    assert len(rows) == 2 and len({r.content_hash for r in rows}) == 1
    assert rows[0].score == rows[1].score


def test_matching_is_deterministic_settings():
    from job_agent.ai.job_matcher import MATCH_SEED, JobMatcher
    from unittest.mock import MagicMock

    ai = MagicMock()
    ai.complete.return_value = GOOD
    JobMatcher(ai).match(_posting(Platform.GREENHOUSE, 1), {"skills": {}})
    kw = ai.complete.call_args.kwargs
    assert kw["temperature"] == 0.0 and kw["seed"] == MATCH_SEED
