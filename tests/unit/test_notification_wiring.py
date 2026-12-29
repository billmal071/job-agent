"""Tests for alert batching, trigger filtering, isolation, and notify-test."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from job_agent.config import (
    DiscordNotificationConfig,
    NotificationsConfig,
    Settings,
    TelegramNotificationConfig,
    WebhookNotificationConfig,
)
from job_agent.notifications import (
    channel_status,
    notify_all,
    send_test_notifications,
)
from job_agent.notifications import service
from job_agent.notifications.base import scrub_secrets
from job_agent.notifications.service import AlertCollector, JobAlert

DISCORD_URL = "https://discord.com/api/webhooks/123456/SECRETTOKENabc"
TG_TOKEN = "123:TELEGRAMSECRET"
POST = "job_agent.notifications.webhook_notifier.urlopen"
TG_POST = "job_agent.notifications.telegram_notifier.urllib.request.urlopen"


def _settings(notifications=None, **kw):
    return Settings(
        _env_file=None,
        anthropic_api_key="k",
        database_url="sqlite:///:memory:",
        flask_secret_key="t",
        notifications=notifications or NotificationsConfig(),
        **kw,
    )


def _alert(kind="queued", i=1, score=0.8):
    return JobAlert(kind, i, f"Job {i}", "Co", "linkedin", f"https://x/{i}", score)


@pytest.fixture(autouse=True)
def _reset():
    service._failure_times.clear()
    yield
    service._failure_times.clear()


def test_trigger_filtering():
    s = _settings(
        NotificationsConfig(
            discord=DiscordNotificationConfig(enabled=True, triggers=["failed"]),
        ),
        discord_webhook_url=DISCORD_URL,
    )
    with patch(POST) as post:
        assert notify_all(s, "t", "m", "queued") == {}
        assert post.call_count == 0
        assert notify_all(s, "t", "m", "failed") == {"discord": True}
        assert post.call_count == 1


def test_disabled_channel_never_sends():
    s = _settings(discord_webhook_url=DISCORD_URL)
    with patch(POST) as post:
        assert notify_all(s, "t", "m", "queued") == {}
    post.assert_not_called()


def test_no_duplicate_discord_when_both_enabled():
    s = _settings(
        NotificationsConfig(
            webhook=WebhookNotificationConfig(enabled=True, triggers=["queued"]),
            discord=DiscordNotificationConfig(enabled=True, triggers=["queued"]),
        ),
        discord_webhook_url=DISCORD_URL,
    )
    with patch(POST) as post:
        res = notify_all(s, "t", "m", "queued")
    assert post.call_count == 1
    assert res["discord"] is True
    assert res["webhook"] is False  # nothing left for generic webhook to send


def test_legacy_webhook_still_sends_discord_when_discord_channel_off():
    s = _settings(
        NotificationsConfig(
            webhook=WebhookNotificationConfig(enabled=True, triggers=["queued"]),
        ),
        discord_webhook_url=DISCORD_URL,
    )
    with patch(POST) as post:
        notify_all(s, "t", "m", "queued")
    assert post.call_count == 1


def test_digest_batches_many_queued_into_one_message():
    s = _settings()
    c = AlertCollector(s)
    for i in range(12):
        c.add(_alert("queued", i, score=i / 20))
    with patch("job_agent.notifications.notify_all") as na:
        c.flush()
    assert na.call_count == 1
    _, title, body, event = na.call_args.args
    assert event == "queued"
    assert title.startswith("12 new matches")
    assert body.count("Job ") == 3  # top 3 only
    assert "Job 11" in body and "http://127.0.0.1:5000/queue/" in body
    assert "http://127.0.0.1:5000/jobs/11" in body and "https://x/11" in body
    assert "0.55" in body and "linkedin" in body


def test_applied_digest_and_failures_individual_and_rate_limited():
    s = _settings()
    c = AlertCollector(s)
    for i in range(3):
        c.add(_alert("auto_applied", i))
    for i in range(8):
        c.add(_alert("failed", 100 + i))
    with patch("job_agent.notifications.notify_all") as na:
        c.flush()
    events = [call.args[3] for call in na.call_args_list]
    assert events.count("auto_applied") == 1
    # 5 individual failures + 1 suppression summary
    assert events.count("failed") == 6
    assert "suppressed" in na.call_args_list[-1].args[2]


def test_hourly_failure_limit_across_flushes():
    s = _settings()
    sent = 0
    for _ in range(6):
        c = AlertCollector(s)
        for i in range(5):
            c.add(_alert("failed", i))
        with patch("job_agent.notifications.notify_all") as na:
            c.flush()
        sent += sum(1 for call in na.call_args_list if "more" not in call.args[1])
    assert sent == service.MAX_FAILURE_ALERTS_PER_HOUR


def test_flush_isolates_failures_and_never_raises():
    s = _settings()
    c = AlertCollector(s)
    c.add(_alert("queued"))
    c.add(_alert("failed", 2))
    with patch("job_agent.notifications.notify_all", side_effect=RuntimeError("boom")):
        c.flush()  # must not raise


def test_channel_failure_does_not_block_others():
    s = _settings(
        NotificationsConfig(
            telegram=TelegramNotificationConfig(enabled=True, triggers=["queued"]),
            discord=DiscordNotificationConfig(enabled=True, triggers=["queued"]),
        ),
        telegram_bot_token=TG_TOKEN,
        telegram_chat_id="1",
        discord_webhook_url=DISCORD_URL,
    )
    with patch(TG_POST, side_effect=OSError("down")), patch(POST) as post:
        res = notify_all(s, "t", "m", "queued")
    assert res == {"telegram": False, "discord": True}
    assert post.call_count == 1


def test_add_job_never_raises_on_bad_object():
    c = AlertCollector(_settings())
    c.add_job("queued", object())
    c.flush()


def test_secrets_not_in_logs():
    s = _settings(
        NotificationsConfig(
            telegram=TelegramNotificationConfig(enabled=True, triggers=["failed"]),
            discord=DiscordNotificationConfig(enabled=True, triggers=["failed"]),
        ),
        telegram_bot_token=TG_TOKEN,
        telegram_chat_id="1",
        discord_webhook_url=DISCORD_URL,
    )
    err = (
        f"bad url https://api.telegram.org/bot{TG_TOKEN}/sendMessage and {DISCORD_URL}"
    )
    with (
        patch(TG_POST, side_effect=OSError(err)),
        patch(POST, side_effect=OSError(err)),
        patch("job_agent.notifications.telegram_notifier.log") as tlog,
        patch("job_agent.notifications.discord_notifier.log") as dlog,
    ):
        notify_all(s, "t", "m", "failed")
    for lg in (tlog, dlog):
        logged = str(lg.error.call_args)
        assert "TELEGRAMSECRET" not in logged
        assert "SECRETTOKENabc" not in logged


def test_scrub_secrets_patterns():
    out = scrub_secrets("https://api.telegram.org/bot999:abc/send and x", ["x1234"])
    assert "999:abc" not in out


def test_send_test_notifications_bypasses_triggers_and_labels():
    s = _settings(
        NotificationsConfig(
            discord=DiscordNotificationConfig(enabled=True, triggers=[]),
            telegram=TelegramNotificationConfig(enabled=True, triggers=[]),
        ),
        discord_webhook_url=DISCORD_URL,
    )
    with patch(POST) as post:
        res = send_test_notifications(s)
    assert res == {"telegram": None, "discord": True}
    assert "TEST" in post.call_args.args[0].data.decode()
    assert channel_status(s)[3]["last_ok"] is True


def test_cli_notify_test_output():
    from job_agent.main import cli

    s = _settings(
        NotificationsConfig(discord=DiscordNotificationConfig(enabled=True)),
        discord_webhook_url=DISCORD_URL,
    )
    with patch("job_agent.main.load_settings", return_value=s), patch(POST):
        r = CliRunner().invoke(cli, ["notify-test"])
    assert r.exit_code == 0
    assert "discord: OK" in r.output
    assert "SECRETTOKEN" not in r.output

    with patch("job_agent.main.load_settings", return_value=_settings()):
        r = CliRunner().invoke(cli, ["notify-test"])
    assert "No notification channels" in r.output


def test_settings_page_shows_status_and_test_button():
    from job_agent.dashboard.app import create_app

    s = _settings(
        NotificationsConfig(discord=DiscordNotificationConfig(enabled=True)),
        discord_webhook_url=DISCORD_URL,
    )
    with patch("job_agent.dashboard.routes.settings_page.get_session") as gs:
        gs.return_value = MagicMock()
        app = create_app(s)
        app.config["TESTING"] = True
        with app.test_client() as client, patch(POST) as post:
            body = client.get("/settings/").get_data(as_text=True)
            assert "Notification Channels" in body
            assert "SECRETTOKEN" not in body
            assert "Send test alert" in body
            r = client.post("/settings/notifications/test")
            assert r.status_code == 302
            assert post.call_count == 1


def _run_pipeline_with_decisions(
    monkeypatch,
    decisions,
    apply_result,
    owner="",
    login_ok=True,
    held=None,
    events=None,
    new_jobs=False,
    dry_run=False,
    discover_only=False,
    repo_out=None,
    skills_error=None,
    repo_setup=None,
    match_results=None,
    cache_results=None,
):
    """Run run_pipeline with mocked drivers/AI/notifier; return notify_all mock."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from job_agent.db.models import JobStatus, Platform
    from job_agent.orchestrator import pipeline

    settings = _settings()
    settings.agent.dry_run = dry_run
    jobs = {}
    created = []

    def _mk(i):
        return SimpleNamespace(
            id=i,
            external_id=f"e{i}",
            platform=Platform.LINKEDIN,
            title=f"Job {i}",
            company="Co",
            url=f"https://x/{i}",
            description="d",
            status=JobStatus.DISCOVERED,
            match_result=None,
            match_attempts=0,
            updated_at=None,
            profile_name=owner,
        )

    postings = [
        (
            SimpleNamespace(
                external_id=f"e{i}",
                platform=Platform.LINKEDIN,
                title=f"Role {i}",
                company="Co",
                location="Remote",
                description="d",
                url=f"https://x/{i}",
                salary=None,
                easy_apply=False,
                remote=False,
            ),
            False,
        )
        for i in range(len(decisions))
    ]
    for i in range(len(decisions)):
        jobs[f"e{i}"] = _mk(i)

    repo = MagicMock()
    if repo_out is not None:
        repo_out["repo"] = repo
    if repo_setup is not None:
        repo_setup(repo)
    repo.get_by_external_id.side_effect = lambda ext, plat: (
        None if new_jobs else jobs[ext]
    )

    def _create(**kw):
        created.append(kw)
        return jobs[kw["external_id"]]

    repo.create.side_effect = _create
    repo.list_by_status.return_value = []
    repo.count_claimable_by_platform.return_value = dict(held or {})
    order = iter(decisions)

    monkeypatch.setattr(pipeline, "load_profile", lambda p: {"search": {}})
    session_mock = MagicMock()
    if events is not None:
        session_mock.commit.side_effect = lambda: events.append("commit")
    monkeypatch.setattr(pipeline, "get_session", lambda s: session_mock)
    match_iter = iter(match_results) if match_results is not None else None
    monkeypatch.setattr(pipeline, "JobRepository", lambda s: repo)
    for name in (
        "MatchResultRepository",
        "ApplicationRepository",
        "AIClient",
        "JobMatcher",
        "ResumeTailor",
        "CoverLetterGenerator",
    ):
        monkeypatch.setattr(pipeline, name, MagicMock())
    pipeline.AIClient.return_value.call_count = 0
    pipeline.JobMatcher.return_value.prefilter.return_value = None
    cache_iter = iter(cache_results) if cache_results is not None else None
    monkeypatch.setattr(
        pipeline,
        "cached_match",
        (lambda **k: next(cache_iter))
        if cache_iter is not None
        else (lambda **k: None),
    )
    monkeypatch.setattr(pipeline, "build_candidate_summary", lambda p: "")
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: nullcontext(MagicMock())
    )
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: MagicMock())

    def _login(*a, **k):
        if isinstance(login_ok, Exception):
            raise login_ok
        return login_ok

    monkeypatch.setattr(pipeline, "_login_driver", _login)
    monkeypatch.setattr(pipeline, "_discover_postings", lambda *a, **k: postings)
    monkeypatch.setattr(
        pipeline,
        "match_job",
        (lambda **k: next(match_iter))
        if match_iter is not None
        else (lambda **k: SimpleNamespace(score=0.9, error=None)),
    )

    def _decide(*a, **k):
        if events is not None:
            events.append("decide")
        return next(order)

    monkeypatch.setattr(pipeline, "decide_job", _decide)

    def _skills(j):
        if events is not None:
            events.append("prep")
        if skills_error is not None:
            raise skills_error
        return []

    monkeypatch.setattr(pipeline, "get_matched_skills_for_job", _skills)
    monkeypatch.setattr(pipeline, "generate_cold_email_draft", lambda **k: None)
    apply_calls = []
    if isinstance(apply_result, Exception):

        def _apply(**k):
            apply_calls.append(k)
            raise apply_result
    else:

        def _apply(**k):
            apply_calls.append(k)
            return "applied" if apply_result else "failed"

    monkeypatch.setattr(pipeline, "apply_to_job", _apply)
    monkeypatch.setattr(
        pipeline,
        "_begin_attempt",
        lambda *a, **k: pipeline.apply_state.Attempt(0, "a", False),
    )

    sent = MagicMock()
    with patch("job_agent.notifications.notify_all", sent):
        sent.result = pipeline.run_pipeline(
            settings, "p.yaml", "linkedin", discover_only=discover_only
        )
    sent.jobs = jobs
    sent.created = created
    sent.session = session_mock
    sent.apply_calls = apply_calls
    return sent


def test_run_pipeline_sends_one_digest_for_queued_matches(monkeypatch):
    sent = _run_pipeline_with_decisions(monkeypatch, ["queue"] * 3, True)
    queued = [c for c in sent.call_args_list if c.args[3] == "queued"]
    assert len(queued) == 1
    assert len(sent.call_args_list) == 1


def test_run_pipeline_failure_sends_rate_limited_alert(monkeypatch):
    n = service.MAX_FAILURE_ALERTS_PER_FLUSH + 3
    sent = _run_pipeline_with_decisions(
        monkeypatch, ["auto_apply"] * n, RuntimeError("boom")
    )
    failed = [c for c in sent.call_args_list if c.args[3] == "failed"]
    # capped individual alerts plus one "suppressed" summary
    assert len(failed) == service.MAX_FAILURE_ALERTS_PER_FLUSH + 1


def test_another_profiles_retried_job_is_left_alone(monkeypatch):
    from job_agent.db.models import JobStatus

    events: list[str] = []
    sent = _run_pipeline_with_decisions(
        monkeypatch, ["auto_apply"], True, owner="bob", events=events
    )
    assert "decide" not in events  # never even decided by this run
    assert sent.apply_calls == []  # nothing was submitted
    # not decided, queued or skipped by this run: the owner's row is untouched
    assert sent.jobs["e0"].status == JobStatus.DISCOVERED


def test_auto_apply_of_own_or_unowned_job_still_submits(monkeypatch):
    for owner in ("", "p"):
        sent = _run_pipeline_with_decisions(
            monkeypatch, ["auto_apply"], True, owner=owner
        )
        assert len(sent.apply_calls) == 1


def test_held_platform_approvals_are_reported_in_the_run_notes(monkeypatch):
    from job_agent.db.models import Platform

    held = {Platform.LINKEDIN: 1}
    sent = _run_pipeline_with_decisions(
        monkeypatch, [], True, login_ok=RuntimeError("login broke"), held=held
    )
    notes = sent.result["notes"]
    assert any(
        "1 approved job not applied because discovery failed" in n
        and "next Run or Apply Approved" in n
        for n in notes
    )


def test_new_job_is_committed_before_the_fallible_auto_apply_preparation(monkeypatch):
    events: list[str] = []
    _run_pipeline_with_decisions(monkeypatch, ["auto_apply"], True, events=events)
    # a rollback during preparation must never discard the new job and match
    decided = events.index("decide")
    assert "commit" in events[decided : events.index("prep")]


def test_new_jobs_stay_unowned_in_read_only_runs(monkeypatch):
    for kwargs in ({"discover_only": True}, {"dry_run": True}):
        sent = _run_pipeline_with_decisions(
            monkeypatch, ["queue"], True, new_jobs=True, **kwargs
        )
        assert sent.created and sent.created[0]["profile_name"] == ""
    sent = _run_pipeline_with_decisions(monkeypatch, ["queue"], True, new_jobs=True)
    assert sent.created[0]["profile_name"] == "p"


def _ai_error():
    from types import SimpleNamespace

    return SimpleNamespace(score=0.0, error=True, discarded=False)


def _discarded():
    from types import SimpleNamespace

    return SimpleNamespace(
        score=0.0, error=False, prefiltered=False, discarded=True, reasoning=""
    )


def test_a_discarded_ai_match_resets_the_failure_streak(monkeypatch):
    # error, error, (reviewer changed the job: discarded), error: with the
    # reset the streak is 1,2,0,1 and the circuit breaker never trips; without
    # it the third error would make three in a row and trip it.
    sent = _run_pipeline_with_decisions(
        monkeypatch,
        ["queue"] * 4,
        True,
        match_results=[_ai_error(), _ai_error(), _discarded(), _ai_error()],
    )
    assert sent.result["circuit_breaker_trips"] == 0
    assert sent.result["errors"] == 3


def test_a_discarded_cache_hit_rolls_back_and_is_not_decided(monkeypatch):
    events: list[str] = []
    sent = _run_pipeline_with_decisions(
        monkeypatch,
        ["queue"],
        True,
        events=events,
        cache_results=[_discarded()],
    )
    assert sent.session.rollback.called  # the claim's transaction was dropped
    assert "decide" not in events  # nothing decided over the reviewer's change
    assert sent.result["skipped"] >= 1


def test_a_new_job_survives_a_preparation_rollback(monkeypatch):
    events: list[str] = []
    sent = _run_pipeline_with_decisions(
        monkeypatch,
        ["auto_apply"],
        True,
        new_jobs=True,
        events=events,
        skills_error=RuntimeError("unreadable"),
    )
    assert sent.created  # the new job was created ...
    decided = events.index("decide")
    # ... and committed before the fallible preparation could roll it back
    assert "commit" in events[decided : events.index("prep")]
