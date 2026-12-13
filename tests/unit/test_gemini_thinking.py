"""Gemini thinking budget is capped for matching and configurable."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from job_agent.ai.client import AIClient
from job_agent.ai.job_matcher import JobMatcher
from job_agent.config import Settings
from job_agent.platforms.base import JobPosting
from job_agent.db.models import Platform


def _client() -> AIClient:
    return AIClient(
        Settings(
            _env_file=None,
            ai_provider="gemini",
            gemini_api_key="k",
            database_url="sqlite:///:memory:",
            flask_secret_key="t",
        )
    )


def _post(client, effort):
    resp = MagicMock()
    resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
    with patch.object(client._http, "post", return_value=resp) as post:
        client._complete_gemini("p", "s", 100, 0.2, effort)
    return post.call_args.kwargs["json"]["generationConfig"]


@pytest.mark.parametrize(
    "effort,budget", [("off", 0), ("low", 256), ("medium", 1024), ("high", 4096)]
)
def test_effort_maps_to_thinking_budget(effort, budget):
    cfg = _post(_client(), effort)
    assert cfg["thinkingConfig"] == {"thinkingBudget": budget}


@pytest.mark.parametrize("effort", [None, "", "default", "bogus"])
def test_no_effort_leaves_dynamic_thinking(effort):
    assert "thinkingConfig" not in _post(_client(), effort)


def test_default_matching_effort_is_low():
    assert Settings(_env_file=None).matching.thinking_effort == "low"


def test_matcher_passes_effort_to_ai():
    ai = MagicMock()
    ai.complete.return_value = '{"score": 0.5, "reasoning": "r"}'
    job = JobPosting(
        external_id="1",
        platform=Platform.GREENHOUSE,
        title="Python Developer",
        company="Co",
        description="python " * 100,
    )
    profile = {"search": {"keywords": ["python developer"]}, "skills": {}}
    JobMatcher(ai, "low").match(job, profile)
    assert ai.complete.call_args.kwargs["effort"] == "low"
    ai.reset_mock()
    JobMatcher(ai).match(job, profile)
    assert "effort" not in ai.complete.call_args.kwargs
