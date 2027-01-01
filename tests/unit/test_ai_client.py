"""Tests for AIClient: provider selection, model guard, retry logic."""

from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest

from job_agent.ai.client import (
    AIClient,
    DEFAULT_MODELS,
    PROVIDER_GROQ,
)
from job_agent.config import Settings


def _settings(**overrides) -> Settings:
    defaults = dict(
        anthropic_api_key="test-key",
        gemini_api_key="test-gemini",
        groq_api_key="test-groq",
        database_url="sqlite:///:memory:",
        flask_secret_key="test-secret",
        ai_fallback_providers=[],
    )
    defaults.update(overrides)
    return Settings(**defaults)


class TestModelMismatch:
    def test_claude_model_with_groq_auto_corrects(self):
        s = _settings(ai_provider="groq")
        s.matching.model = "claude-sonnet-4-20250514"
        with patch("job_agent.ai.client.anthropic", create=True):
            client = AIClient(s)
        assert client.model == DEFAULT_MODELS[PROVIDER_GROQ]

    def test_claude_model_with_anthropic_kept(self):
        s = _settings(ai_provider="anthropic")
        s.matching.model = "claude-sonnet-4-20250514"
        with patch("job_agent.ai.client.anthropic", create=True):
            client = AIClient(s)
        assert client.model == "claude-sonnet-4-20250514"


class TestProviderValidation:
    def test_unknown_provider_raises(self):
        s = _settings(ai_provider="unknown_provider")
        with pytest.raises(ValueError, match="Unknown AI provider"):
            AIClient(s)

    def test_missing_groq_key_raises(self):
        s = _settings(ai_provider="groq", groq_api_key="")
        with pytest.raises(ValueError, match="Groq API key required"):
            AIClient(s)


class TestErrorClassification:
    def test_auth_error_no_retry(self):
        assert AIClient._classify_error("401 unauthorized") == "auth"
        assert AIClient._classify_error("403 forbidden") == "auth"

    def test_rate_limit_error(self):
        assert AIClient._classify_error("429 rate limit exceeded") == "rate_limit"
        assert AIClient._classify_error("rate limited") == "rate_limit"

    def test_server_error(self):
        assert AIClient._classify_error("500 internal server error") == "server"
        assert AIClient._classify_error("502 bad gateway") == "server"

    def test_other_error(self):
        assert AIClient._classify_error("something went wrong") == "other"


class TestRetryBehaviour:
    def test_auth_error_raises_immediately(self):
        s = _settings(ai_provider="groq")
        with patch("job_agent.ai.client.anthropic", create=True):
            client = AIClient(s)

        with patch.object(client, "_complete_openai_compat") as mock_complete:
            mock_complete.side_effect = Exception("401 Unauthorized")
            with pytest.raises(Exception, match="401 Unauthorized"):
                client.complete("hello", retries=3)
            # Should be called only once (no retries on auth error)
            assert mock_complete.call_count == 1


class TestCompletionRouting:
    def test_groq_routes_to_openai_compat(self):
        s = _settings(ai_provider="groq")
        client = AIClient(s)
        with patch.object(client, "_complete_openai_compat", return_value="ok") as m:
            result = client.complete("hello")
        assert result == "ok"
        m.assert_called_once()

    def test_gemini_routes_to_gemini(self):
        s = _settings(ai_provider="gemini")
        client = AIClient(s)
        with patch.object(client, "_complete_gemini", return_value="ok") as m:
            result = client.complete("hello")
        assert result == "ok"
        m.assert_called_once()

    def test_ollama_routes_to_ollama(self):
        s = _settings(ai_provider="ollama")
        client = AIClient(s)
        with patch.object(client, "_complete_ollama", return_value="ok") as m:
            result = client.complete("hello")
        assert result == "ok"
        m.assert_called_once()

    def test_anthropic_routes_to_anthropic(self):
        s = _settings(ai_provider="anthropic")
        with patch("job_agent.ai.client.anthropic", create=True):
            client = AIClient(s)
        with patch.object(client, "_complete_anthropic", return_value="ok") as m:
            result = client.complete("hello")
        assert result == "ok"
        m.assert_called_once()

    def test_openrouter_routes_to_openai_compat(self):
        s = _settings(ai_provider="openrouter", openrouter_api_key="test-or")
        client = AIClient(s)
        with patch.object(client, "_complete_openai_compat", return_value="ok") as m:
            result = client.complete("hello")
        assert result == "ok"
        m.assert_called_once()


class TestGroqRateLimiting:
    def test_groq_has_min_interval(self):
        s = _settings(ai_provider="groq")
        client = AIClient(s)
        assert client._min_call_interval == 4.0

    def test_non_groq_has_no_interval(self):
        s = _settings(ai_provider="gemini")
        client = AIClient(s)
        assert client._min_call_interval == 0.0


class TestRetryBackoff:
    @patch("job_agent.ai.client.time")
    def test_rate_limit_retries_then_succeeds(self, mock_time):
        mock_time.time.return_value = 100.0
        mock_time.sleep = MagicMock()

        s = _settings(ai_provider="groq")
        client = AIClient(s)
        client._last_call_time = 0

        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise Exception("429 rate limit exceeded")
            return "success"

        with patch.object(client, "_complete_openai_compat", side_effect=side_effect):
            result = client.complete("hello", retries=3)

        assert result == "success"
        assert call_count == 3

    @patch("job_agent.ai.client.time")
    def test_server_error_retries_then_succeeds(self, mock_time):
        mock_time.time.return_value = 100.0
        mock_time.sleep = MagicMock()

        s = _settings(ai_provider="gemini")
        client = AIClient(s)

        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise Exception("502 bad gateway")
            return "recovered"

        with patch.object(client, "_complete_gemini", side_effect=side_effect):
            result = client.complete("hello", retries=3)

        assert result == "recovered"
        assert call_count == 2

    @patch("job_agent.ai.client.time")
    def test_other_error_exhausts_retries(self, mock_time):
        mock_time.time.return_value = 100.0
        mock_time.sleep = MagicMock()

        s = _settings(ai_provider="gemini")
        client = AIClient(s)

        with patch.object(
            client, "_complete_gemini", side_effect=Exception("weird error")
        ):
            with pytest.raises(Exception, match="weird error"):
                client.complete("hello", retries=2)


class TestGeminiCompletion:
    def test_parses_valid_response(self):
        s = _settings(ai_provider="gemini")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Hello world"}]}}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
        }
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            result = client._complete_gemini("prompt", "system", 100, 0.3)

        assert result == "Hello world"

    def test_raises_on_no_candidates(self):
        s = _settings(ai_provider="gemini")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {"candidates": []}
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            with pytest.raises(RuntimeError, match="no candidates"):
                client._complete_gemini("prompt", "", 100, 0.3)


class TestOpenAICompatCompletion:
    def test_parses_valid_response(self):
        s = _settings(ai_provider="groq")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "AI response"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            result = client._complete_openai_compat(
                "https://api.groq.com/openai/v1",
                "test-key",
                "prompt",
                "system",
                100,
                0.3,
            )

        assert result == "AI response"

    def test_raises_on_no_choices(self):
        s = _settings(ai_provider="groq")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {"choices": []}
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            with pytest.raises(RuntimeError, match="no choices"):
                client._complete_openai_compat(
                    "https://api.groq.com/openai/v1",
                    "test-key",
                    "prompt",
                    "",
                    100,
                    0.3,
                )


class TestGroqReasoningModel:
    def _post(self, model, effort=None, max_tokens=128):
        client = AIClient(_settings(ai_provider="groq"))
        client.model = model
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        with patch.object(client._http, "post", return_value=resp) as post:
            client._complete_openai_compat(
                "https://api.groq.com/openai/v1",
                "k",
                "p",
                "",
                max_tokens,
                0.0,
                effort=effort,
            )
        return post.call_args.kwargs["json"]

    def test_gpt_oss_gets_low_effort_and_headroom(self):
        payload = self._post("openai/gpt-oss-120b")
        assert payload["reasoning_effort"] == "low"
        assert payload["max_tokens"] == 128 + 512

    def test_headroom_is_capped_at_model_limit(self):
        assert (
            self._post("openai/gpt-oss-120b", max_tokens=65536)["max_tokens"] == 65536
        )

    @pytest.mark.parametrize("requested", [65537, 66000, 200000])
    def test_budget_never_exceeds_model_limit(self, requested):
        payload = self._post("openai/gpt-oss-120b", max_tokens=requested)
        assert payload["max_tokens"] == 65536

    def test_effort_is_honoured_and_unknown_falls_back_to_low(self):
        assert self._post("openai/gpt-oss-120b", "high")["reasoning_effort"] == "high"
        assert self._post("openai/gpt-oss-120b", "off")["reasoning_effort"] == "low"

    def test_non_reasoning_model_is_untouched(self):
        payload = self._post("llama-3.1-8b-instant")
        assert "reasoning_effort" not in payload
        assert payload["max_tokens"] == 128

    def test_openai_provider_pointed_at_groq_sends_one_token_field(self):
        client = AIClient(
            _settings(
                ai_provider="openai",
                openai_api_key="k",
                openai_base_url="https://api.groq.com/openai/v1/",
                openai_model="openai/gpt-oss-120b",
            )
        )
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        with patch.object(client._http, "post", return_value=resp) as post:
            client.complete("hi", max_tokens=128)
        payload = post.call_args.kwargs["json"]
        assert payload["max_completion_tokens"] == 128 + 512
        assert "max_tokens" not in payload
        assert payload["reasoning_effort"] == "low"

    def test_dispatch_passes_effort_through(self):
        client = AIClient(_settings(ai_provider="groq"))
        with patch.object(client, "_complete_openai_compat", return_value="ok") as m:
            client.complete("hi", effort="medium")
        assert m.call_args.kwargs["effort"] == "medium"


class TestOllamaCompletion:
    def test_parses_valid_response(self):
        s = _settings(ai_provider="ollama")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {"message": {"content": "Local LLM response"}}
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            result = client._complete_ollama("prompt", "system", 100, 0.3)

        assert result == "Local LLM response"

    def test_raises_on_empty_response(self):
        s = _settings(ai_provider="ollama")
        client = AIClient(s)

        mock_response = MagicMock()
        mock_response.json.return_value = {"message": {"content": ""}}
        mock_response.raise_for_status = MagicMock()

        with patch.object(client._http, "post", return_value=mock_response):
            with pytest.raises(RuntimeError, match="empty response"):
                client._complete_ollama("prompt", "", 100, 0.3)


class TestOpenAIProvider:
    def _client(self, **kw):
        return AIClient(
            _settings(
                ai_provider="openai", openai_api_key="sk-test1234567890abcdef", **kw
            )
        )

    def test_missing_key_raises(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(ValueError, match="OpenAI API key required"):
            AIClient(_settings(ai_provider="openai", openai_api_key=""))

    def test_model_configurable(self):
        assert self._client(openai_model="m-x").model == "m-x"
        assert self._client().model == DEFAULT_MODELS["openai"]

    def test_env_aliases(self, monkeypatch):
        monkeypatch.delenv("JOB_AGENT_OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-std")
        assert Settings(_env_file=None).openai_api_key == "sk-std"
        monkeypatch.setenv("JOB_AGENT_OPENAI_API_KEY", "sk-prefixed")
        assert Settings(_env_file=None).openai_api_key == "sk-prefixed"

    def test_empty_prefixed_key_does_not_shadow_standard(self, monkeypatch):
        monkeypatch.setenv("JOB_AGENT_OPENAI_API_KEY", "")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-std")
        assert Settings(_env_file=None).openai_api_key == "sk-std"
        monkeypatch.setenv("JOB_AGENT_OPENAI_API_KEY", "sk-prefixed")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        assert Settings(_env_file=None).openai_api_key == "sk-prefixed"

    def test_request_uses_bearer_header_and_base_url(self):
        client = self._client(openai_base_url="https://proxy.example/v1/")
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "hi"}}]}
        with patch.object(client._http, "post", return_value=resp) as post:
            assert client.complete("p", system="s") == "hi"
        url = post.call_args.args[0]
        assert url == "https://proxy.example/v1/chat/completions"
        assert "sk-" not in url
        auth = post.call_args.kwargs["headers"]["Authorization"]
        assert auth.startswith("Bearer sk-")
        payload = post.call_args.kwargs["json"]
        assert payload["max_completion_tokens"] == 4096
        assert "max_tokens" not in payload and "temperature" not in payload

    def test_legacy_model_keeps_temperature(self):
        client = self._client(openai_model="gpt-4.1-mini")
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "hi"}}]}
        with patch.object(client._http, "post", return_value=resp) as post:
            client.complete("p")
        assert post.call_args.kwargs["json"]["temperature"] == 0.3

    @patch("job_agent.ai.client.time")
    def test_rate_limit_retries_then_succeeds(self, mock_time):
        mock_time.time.return_value = 0
        client = self._client()
        ok = MagicMock()
        ok.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        with patch.object(
            client._http, "post", side_effect=[Exception("429 rate limit"), ok]
        ):
            assert client.complete("p") == "ok"
        assert mock_time.sleep.called

    def test_key_scrubbed_from_logs(self):
        from job_agent.utils.logging import scrub_secrets

        self._client()
        for key in ("sk-test1234567890abcdef", "sk-proj-AbC123_xyz-0987654321QWERT"):
            out = scrub_secrets(f"401 Incorrect API key provided: {key}.")
            assert key not in out


class TestProviderChain:
    """401/403 marks a provider unavailable and falls through the chain."""

    @staticmethod
    def _chain_settings(**kw):
        opts = dict(
            ai_provider="groq",
            groq_api_key="bad",
            gemini_api_key="g",
            openai_api_key="o",
            openrouter_api_key="r",
            ai_fallback_providers=["gemini", "openai", "openrouter", "ollama"],
        )
        opts.update(kw)
        return _settings(**opts)

    def test_chain_order_skips_unconfigured_and_dedupes(self):
        s = self._chain_settings(openrouter_api_key="")
        client = AIClient(s)
        assert client._provider_chain() == ["groq", "gemini", "openai", "ollama"]

    def test_groq_401_falls_through_to_gemini_and_is_skipped_afterwards(self):
        client = AIClient(self._chain_settings())
        groq = MagicMock(side_effect=Exception("401 Unauthorized"))
        gemini = MagicMock(return_value="from-gemini")
        with (
            patch.object(client, "_complete_openai_compat", groq),
            patch.object(client, "_complete_gemini", gemini),
        ):
            assert client.complete("a", retries=3) == "from-gemini"
            assert client.complete("b", retries=3) == "from-gemini"
        assert groq.call_count == 1  # no retry, never asked again
        assert list(client.unavailable) == ["groq"]
        assert client.provider == "groq"  # state restored

    def test_403_also_counts_and_next_provider_uses_its_own_model(self):
        s = self._chain_settings(gemini_model="gem-x")
        client = AIClient(s)
        seen = []

        def gem(prompt, system, mt, temp, effort=None, seed=None):
            seen.append((client.provider, client.model))
            raise Exception("403 Forbidden")

        def compat(base, key, *a, **k):
            seen.append((client.provider, client.model, base))
            if "openai.com" in base:
                return "from-openai"
            raise Exception("401 Unauthorized")

        with (
            patch.object(client, "_complete_gemini", side_effect=gem),
            patch.object(client, "_complete_openai_compat", side_effect=compat),
        ):
            assert client.complete("a") == "from-openai"
        assert set(client.unavailable) == {"groq", "gemini"}
        assert seen[1] == ("gemini", "gem-x")
        assert seen[2][0] == "openai"
        assert client.model == DEFAULT_MODELS["groq"]

    def test_all_providers_unavailable_raises_last_error(self):
        client = AIClient(self._chain_settings(openrouter_api_key=""))
        with (
            patch.object(
                client,
                "_complete_openai_compat",
                side_effect=Exception("401 Unauthorized"),
            ),
            patch.object(
                client, "_complete_gemini", side_effect=Exception("403 Forbidden")
            ),
            patch.object(client, "_complete_ollama", side_effect=Exception("401 nope")),
        ):
            with pytest.raises(Exception, match="nope"):
                client.complete("a")
            # later calls skip everything without touching a provider
            with pytest.raises(RuntimeError, match="no provider available.*nope"):
                client.complete("b")
        assert set(client.unavailable) == {"groq", "gemini", "openai", "ollama"}

    def test_transient_failure_falls_back_without_marking_unavailable(self):
        client = AIClient(self._chain_settings())
        with (
            patch("job_agent.ai.client.time") as mock_time,
            patch.object(
                client,
                "_complete_openai_compat",
                side_effect=Exception("boom"),
            ) as compat,
            patch.object(client, "_complete_gemini", return_value="ok"),
        ):
            mock_time.time.return_value = 100.0
            assert client.complete("a", retries=2) == "ok"
        assert compat.call_count == 2
        assert client.unavailable == {}

    def test_seed_reaches_provider_payloads(self):
        client = AIClient(self._chain_settings())
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "x"}}]}
        with patch.object(client._http, "post", return_value=resp) as post:
            client._complete_openai_compat("http://b", "k", "p", "", 10, 0.0, seed=42)
        payload = post.call_args.kwargs["json"]
        assert payload["seed"] == 42 and payload["temperature"] == 0.0
