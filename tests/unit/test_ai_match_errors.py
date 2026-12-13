"""AI failures must not score/skip jobs; Gemini key must never be logged."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import httpx

from job_agent.ai.client import AIClient
from job_agent.ai.job_matcher import JobMatcher, MatchScore
from job_agent.config import Settings
from job_agent.db.models import JobStatus, Platform
from job_agent.db.repository import JobRepository, MatchResultRepository
from job_agent.orchestrator.pipeline_steps import match_job
from job_agent.platforms.base import JobPosting
from job_agent.utils.logging import (
    SecretScrubFilter,
    register_secrets,
    scrub_secrets,
)

KEY = "AIzaSyFAKEKEY1234567890abcdefghijk"


def _settings(**kw) -> Settings:
    d = dict(
        _env_file=None,
        ai_provider="gemini",
        gemini_api_key=KEY,
        database_url="sqlite:///:memory:",
        flask_secret_key="s",
    )
    d.update(kw)
    return Settings(**d)


def _posting() -> JobPosting:
    return JobPosting(
        external_id="1",
        platform=Platform.LINKEDIN,
        title="Python Developer",
        company="Co",
        location="Remote",
        description="Python SQL role",
    )


def test_matcher_flags_ai_failure_as_error():
    ai = MagicMock()
    ai.complete.side_effect = RuntimeError("429 Too Many Requests")
    score = JobMatcher(ai).match(_posting(), {"name": "p"})
    assert score.error is True
    assert score.score != 0.5


def test_matcher_flags_unparseable_response_as_error():
    ai = MagicMock()
    ai.complete.return_value = "not json at all"
    score = JobMatcher(ai).match(_posting(), {"name": "p"})
    assert score.error is True


def test_match_job_error_stores_nothing_and_keeps_job_pending(db_session):
    jobs = JobRepository(db_session)
    repo = MatchResultRepository(db_session)
    p = _posting()
    job = jobs.create(
        external_id=p.external_id,
        platform=p.platform,
        title=p.title,
        company=p.company,
        location=p.location,
        description=p.description,
        url="u",
    )
    db_session.commit()
    matcher = MagicMock()
    matcher.match.return_value = MatchScore(score=0.0, error=True)
    match_job(job=job, posting=p, matcher=matcher, match_repo=repo, profile={})
    assert repo.get_by_job_id(job.id) is None
    assert job.status == JobStatus.DISCOVERED


def test_gemini_key_sent_in_header_not_url():
    client = AIClient(_settings())
    resp = MagicMock()
    resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
    with patch.object(client._http, "post", return_value=resp) as post:
        client._complete_gemini("p", "", 10, 0.1)
    url = post.call_args.args[0]
    assert KEY not in url and "key=" not in url
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == KEY


def test_gemini_model_configurable_and_used_for_fallback():
    s = _settings(
        ai_provider="groq", groq_api_key="gsk_x" * 5, gemini_model="gemini-custom"
    )
    assert AIClient(s)._model_for_fallback("gemini") == "gemini-custom"
    assert "2.0" not in AIClient(_settings()).model
    assert AIClient(_settings(gemini_model="m-1")).model == "m-1"


def test_rate_limit_wait_honors_retry_after():
    req = httpx.Request("POST", "https://x")
    resp = httpx.Response(429, headers={"retry-after": "7"}, request=req)
    err = httpx.HTTPStatusError("429", request=req, response=resp)
    assert 7 <= AIClient._rate_limit_wait(err, 0) <= 8
    assert 2 <= AIClient._rate_limit_wait(Exception("429"), 0) <= 3


def test_scrub_secrets_patterns():
    assert KEY not in scrub_secrets(f"POST https://g/v1:gen?key={KEY} 404")
    assert KEY not in scrub_secrets(f"bare {KEY}")
    assert "abc12345678" not in scrub_secrets("Authorization: Bearer abc12345678")


def test_no_log_line_contains_key():
    register_secrets(KEY)
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    cap = Capture()
    cap.addFilter(SecretScrubFilter())
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(cap)
    root.setLevel(logging.DEBUG)
    try:
        logging.getLogger("httpx").warning(
            "HTTP Request: POST https://g/v1beta/models/m:generateContent?key=%s",
            KEY,
        )
        ai = MagicMock()
        ai.complete.side_effect = RuntimeError(f"404 for url ...?key={KEY}")
        JobMatcher(ai).match(_posting(), {"name": "p"})
    finally:
        root.removeHandler(cap)
        root.setLevel(old_level)
    assert lines
    assert all(KEY not in line for line in lines)


def _seed_requeue_db(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from job_agent.db.models import Base

    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    jobs = JobRepository(session)
    matches = MatchResultRepository(session)
    specs = [
        ("bad", JobStatus.SKIPPED, 0.5, ["match_error"]),
        ("lowscore", JobStatus.SKIPPED, 0.2, []),
        ("half", JobStatus.SKIPPED, 0.5, []),
        ("queued", JobStatus.QUEUED, 0.5, ["match_error"]),
    ]
    ids = {}
    for ext, status, score, flags in specs:
        j = jobs.create(
            external_id=ext,
            platform=Platform.LINKEDIN,
            title=ext,
            company="Co",
            url="http://x",
            status=status,
        )
        matches.create(job_id=j.id, score=score, red_flags=flags)
        ids[ext] = j.id
    session.commit()
    return session, ids


def test_requeue_match_errors_dry_run_changes_nothing(tmp_path):
    from job_agent.orchestrator.pipeline_steps import requeue_match_errors

    session, ids = _seed_requeue_db(tmp_path)
    assert requeue_match_errors(session) == {"found": 1, "requeued": 0}
    assert JobRepository(session).get_by_id(ids["bad"]).status == JobStatus.SKIPPED


def test_requeue_match_errors_apply_resets_only_target(tmp_path):
    from job_agent.orchestrator.pipeline_steps import requeue_match_errors

    session, ids = _seed_requeue_db(tmp_path)
    assert requeue_match_errors(session, apply=True) == {"found": 1, "requeued": 1}
    jobs = JobRepository(session)
    assert jobs.get_by_id(ids["bad"]).status == JobStatus.DISCOVERED
    assert jobs.get_by_id(ids["bad"]).match_result is None
    assert jobs.get_by_id(ids["lowscore"]).status == JobStatus.SKIPPED
    assert jobs.get_by_id(ids["half"]).status == JobStatus.SKIPPED
    assert jobs.get_by_id(ids["queued"]).status == JobStatus.QUEUED
    assert requeue_match_errors(session) == {"found": 0, "requeued": 0}


def test_rate_limit_wait_does_not_shorten_long_retry_after():
    req = httpx.Request("POST", "https://x")
    resp = httpx.Response(429, headers={"retry-after": "120"}, request=req)
    err = httpx.HTTPStatusError("429", request=req, response=resp)
    assert 120 <= AIClient._rate_limit_wait(err, 0) <= 121
    resp = httpx.Response(429, headers={"retry-after": "99999"}, request=req)
    err = httpx.HTTPStatusError("429", request=req, response=resp)
    assert AIClient._rate_limit_wait(err, 0) == 300.0


def test_retry_after_http_date_parsed_and_clamped():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    req = httpx.Request("POST", "https://x")
    future = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True
    )
    past = format_datetime(
        datetime.now(timezone.utc) - timedelta(seconds=60), usegmt=True
    )
    for hdr, lo, hi in ((future, 55, 62), (past, 0, 1.01), ("-5", 0, 1.01)):
        resp = httpx.Response(429, headers={"retry-after": hdr}, request=req)
        err = httpx.HTTPStatusError("429", request=req, response=resp)
        assert lo <= AIClient._rate_limit_wait(err, 0) <= hi
    resp = httpx.Response(429, headers={"retry-after": "garbage"}, request=req)
    err = httpx.HTTPStatusError("429", request=req, response=resp)
    assert 2 <= AIClient._rate_limit_wait(err, 0) <= 3


def test_no_rate_limit_sleep_after_final_attempt():
    client = AIClient(_settings(ai_provider="groq", groq_api_key="gsk_x" * 5))
    client._fallback_provider = "gemini"
    client._fallback_model = "m"
    req = httpx.Request("POST", "https://x")
    resp = httpx.Response(429, headers={"retry-after": "300"}, request=req)
    err = httpx.HTTPStatusError("429", request=req, response=resp)
    with (
        patch.object(client, "_complete_openai_compat", side_effect=err),
        patch.object(client, "_complete_gemini", return_value="ok"),
        patch("job_agent.ai.client.time.sleep") as sleep,
    ):
        assert client.complete("p", retries=1) == "ok"
    assert all(c.args[0] < 100 for c in sleep.call_args_list)


def _capture_logs(json_output: bool):
    import io
    import sys

    from job_agent.utils.logging import get_logger, setup_logging

    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    buf = io.StringIO()
    old_stderr = sys.stderr
    sys.stderr = buf
    try:
        root.handlers = []
        setup_logging("DEBUG", json_output=json_output)
        register_secrets(KEY)
        log = get_logger("t")
        log.info("req", headers={"x-goog-api-key": KEY, "l": [KEY, {"k": KEY}]})
        try:
            raise RuntimeError(f"boom {KEY}")
        except RuntimeError:
            log.exception("request_failed")
    finally:
        sys.stderr = old_stderr
        root.handlers = old_handlers
        root.setLevel(old_level)
    return buf.getvalue()


def test_nested_fields_and_exception_text_redacted_json():
    out = _capture_logs(json_output=True)
    assert "request_failed" in out and "x-goog-api-key" in out
    assert KEY not in out


def test_nested_fields_and_exception_text_redacted_console():
    out = _capture_logs(json_output=False)
    assert "request_failed" in out and "RuntimeError" in out
    assert KEY not in out


def test_feed_effective_score_treats_legacy_flags_as_unscored(tmp_path):
    from sqlalchemy import select

    from job_agent.dashboard.routes.feed import _effective_score

    session, ids = _seed_requeue_db(tmp_path)
    jobs = JobRepository(session)
    for ext, flags in (("parse", ["parse_error"]), ("dash", ["match-error"])):
        j = jobs.create(
            external_id=ext,
            platform=Platform.LINKEDIN,
            title=ext,
            company="Co",
            url="http://x",
            status=JobStatus.DISCOVERED,
        )
        MatchResultRepository(session).create(job_id=j.id, score=0.5, red_flags=flags)
        ids[ext] = j.id
    session.commit()
    from job_agent.db.models import MatchResult

    rows = dict(session.execute(select(MatchResult.job_id, _effective_score())).all())
    assert rows[ids["bad"]] is None
    assert rows[ids["parse"]] is None
    assert rows[ids["dash"]] == 0.5  # '_' is not a wildcard
    assert rows[ids["half"]] == 0.5
