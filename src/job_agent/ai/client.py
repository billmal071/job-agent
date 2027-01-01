"""Multi-provider AI client with retry logic.

Supports: Anthropic Claude, Google Gemini, Groq, OpenRouter, OpenAI, Ollama (local).
"""

from __future__ import annotations

import random
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import time
from typing import Any

import httpx

from job_agent.config import Settings
from job_agent.utils.logging import get_logger, register_secrets, scrub_secrets

log = get_logger(__name__)

# Provider constants
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_GEMINI = "gemini"
PROVIDER_GROQ = "groq"
PROVIDER_OPENROUTER = "openrouter"
PROVIDER_OPENAI = "openai"
PROVIDER_OLLAMA = "ollama"

# Default models per provider
DEFAULT_MODELS = {
    PROVIDER_ANTHROPIC: "claude-sonnet-4-20250514",
    PROVIDER_GEMINI: "gemini-flash-latest",  # overridden by settings.gemini_model
    PROVIDER_GROQ: "openai/gpt-oss-120b",  # llama-3.3-70b-versatile was retired
    PROVIDER_OPENROUTER: "google/gemini-2.0-flash-exp:free",
    PROVIDER_OPENAI: "gpt-6-luna",  # overridden by settings.openai_model
    PROVIDER_OLLAMA: "llama3.1",
}

# API base URLs
API_URLS = {
    PROVIDER_GEMINI: "https://generativelanguage.googleapis.com/v1beta",
    PROVIDER_GROQ: "https://api.groq.com/openai/v1",
    PROVIDER_OPENROUTER: "https://openrouter.ai/api/v1",
    PROVIDER_OPENAI: "https://api.openai.com/v1",  # overridden by settings.openai_base_url
    PROVIDER_OLLAMA: "http://localhost:11434",  # overridden by settings.ollama_url
}


# Groq reasoning models (gpt-oss) count reasoning tokens against max_tokens, so a
# small cap can be spent entirely on reasoning and return empty content. We set
# a low reasoning_effort and add headroom on top of the caller's answer budget.
# The headroom is sized for low effort: only matching passes a higher one, and its
# 4096-token budget already leaves room for the extra reasoning.
GROQ_REASONING_PREFIXES = ("openai/gpt-oss",)
GROQ_REASONING_HEADROOM = 512
GROQ_MAX_OUTPUT_TOKENS = 65536
GROQ_REASONING_EFFORTS = ("low", "medium", "high")


# Upper bound on a single rate-limit sleep; honours a provider's Retry-After.
MAX_RETRY_AFTER = 300.0


# Gemini "thinking" token budgets per effort level. "off" disables thinking;
# "default" (or any unknown value) leaves the model's dynamic budget alone.
GEMINI_THINKING_BUDGETS: dict[str, int] = {
    "off": 0,
    "low": 256,
    "medium": 1024,
    "high": 4096,
}


class AIClient:
    """Multi-provider AI client with retry and error handling.

    Supports Anthropic Claude, Google Gemini, Groq, OpenRouter, OpenAI, and Ollama.
    Configure via settings or environment variables:
        - JOB_AGENT_AI_PROVIDER: anthropic|gemini|groq|openrouter|openai|ollama
        - JOB_AGENT_ANTHROPIC_API_KEY: for Anthropic
        - JOB_AGENT_GEMINI_API_KEY: for Google Gemini
        - JOB_AGENT_GROQ_API_KEY: for Groq
        - JOB_AGENT_OPENROUTER_API_KEY: for OpenRouter
        - JOB_AGENT_OPENAI_API_KEY (or OPENAI_API_KEY): for OpenAI
        - Ollama requires no API key (runs locally)
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.provider = settings.ai_provider
        if self.provider == PROVIDER_GEMINI:
            default_model = settings.gemini_model
        elif self.provider == PROVIDER_OPENAI:
            default_model = settings.openai_model
        else:
            default_model = DEFAULT_MODELS.get(
                self.provider, DEFAULT_MODELS[PROVIDER_GEMINI]
            )
        self.model = settings.matching.model or default_model
        self._primary_provider = self.provider
        register_secrets(
            settings.gemini_api_key,
            settings.groq_api_key,
            settings.openrouter_api_key,
            settings.openai_api_key,
            settings.anthropic_api_key,
        )
        self._http = httpx.Client(timeout=60)
        # Providers that answered 401/403: skipped for the rest of the run.
        self.unavailable: dict[str, str] = {}
        self._last_call_time: float = 0
        self.call_count: int = 0
        # Groq free tier: 30 req/min + daily token limits. Space calls to avoid 429s.
        self._base_call_interval: float = 4.0 if self.provider == PROVIDER_GROQ else 0.0
        self._min_call_interval: float = self._base_call_interval
        self._consecutive_429s: int = 0

        # Guard against model-provider mismatch
        if "claude" in self.model.lower() and self.provider != PROVIDER_ANTHROPIC:
            default = default_model
            log.warning(
                "model_provider_mismatch",
                model=self.model,
                provider=self.provider,
                fallback=default,
            )
            self.model = default

        # Validate provider config
        if self.provider == PROVIDER_ANTHROPIC:
            if not settings.anthropic_api_key:
                raise ValueError(
                    "Anthropic API key required. Set JOB_AGENT_ANTHROPIC_API_KEY env var."
                )
            import anthropic

            self._anthropic = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        elif self.provider == PROVIDER_GEMINI:
            if not settings.gemini_api_key:
                raise ValueError(
                    "Gemini API key required. Get a free key at https://aistudio.google.com/apikey\n"
                    "Set JOB_AGENT_GEMINI_API_KEY env var."
                )
        elif self.provider == PROVIDER_GROQ:
            if not settings.groq_api_key:
                raise ValueError(
                    "Groq API key required. Get a free key at https://console.groq.com\n"
                    "Set JOB_AGENT_GROQ_API_KEY env var."
                )
        elif self.provider == PROVIDER_OPENROUTER:
            if not settings.openrouter_api_key:
                raise ValueError(
                    "OpenRouter API key required. Get one at https://openrouter.ai/keys\n"
                    "Set JOB_AGENT_OPENROUTER_API_KEY env var."
                )
        elif self.provider == PROVIDER_OPENAI:
            if not settings.openai_api_key:
                raise ValueError(
                    "OpenAI API key required. Get one at https://platform.openai.com/api-keys\n"
                    "Set JOB_AGENT_OPENAI_API_KEY (or OPENAI_API_KEY) env var."
                )
        elif self.provider == PROVIDER_OLLAMA:
            pass  # No API key needed
        else:
            raise ValueError(
                f"Unknown AI provider: {self.provider}. "
                f"Supported: {PROVIDER_ANTHROPIC}, {PROVIDER_GEMINI}, {PROVIDER_GROQ}, "
                f"{PROVIDER_OPENROUTER}, {PROVIDER_OPENAI}, {PROVIDER_OLLAMA}"
            )

        # Use configurable Ollama URL
        if self.provider == PROVIDER_OLLAMA and settings.ollama_url:
            self._ollama_url = settings.ollama_url
        else:
            self._ollama_url = API_URLS[PROVIDER_OLLAMA]

        log.info("ai_client_init", provider=self.provider, model=self.model)

    def complete(
        self,
        prompt: str,
        system: str = "",
        max_tokens: int = 4096,
        temperature: float = 0.3,
        retries: int = 3,
        effort: str | None = None,
        seed: int | None = None,
    ) -> str:
        """Send a completion request with retry logic and provider fallback.

        ``effort`` (off/low/medium/high) caps Gemini's thinking budget for
        latency-sensitive calls such as matching. Groq's gpt-oss models take
        low/medium/high as ``reasoning_effort`` (anything else means low);
        other providers ignore it.
        ``seed`` makes sampling reproducible where the provider supports it.

        The configured provider is tried first, then each available entry of
        ``ai_fallback_providers``. A provider answering 401/403 is marked
        unavailable for the rest of this client's life (logged once, see
        :attr:`unavailable`) and skipped on later calls.
        """
        last_err: Exception | None = None
        for prov in self._provider_chain():
            if prov in self.unavailable:
                continue
            if prov != self.provider:
                log.info("ai_fallback", from_provider=self.provider, to_provider=prov)
            try:
                with self._using(prov):
                    return self._complete_one(
                        prov,
                        prompt,
                        system,
                        max_tokens,
                        temperature,
                        retries,
                        effort,
                        seed,
                    )
            except Exception as e:
                last_err = e
                if self._classify_error(str(e).lower()) == "auth":
                    self._mark_unavailable(prov, e)
                else:
                    log.error(
                        "ai_provider_failed", provider=prov, error=scrub_secrets(str(e))
                    )
        if last_err is not None:
            raise last_err
        detail = "; ".join(f"{p}: {r}" for p, r in self.unavailable.items())
        raise RuntimeError(
            f"AI completion failed: no provider available ({detail or 'none configured'})"
        )

    # -- provider chain ------------------------------------------------------

    def _provider_configured(self, prov: str) -> bool:
        s = self.settings
        return {
            PROVIDER_ANTHROPIC: bool(s.anthropic_api_key),
            PROVIDER_GEMINI: bool(s.gemini_api_key),
            PROVIDER_GROQ: bool(s.groq_api_key),
            PROVIDER_OPENROUTER: bool(s.openrouter_api_key),
            PROVIDER_OPENAI: bool(s.openai_api_key),
            PROVIDER_OLLAMA: True,
        }.get(prov, False)

    def _provider_chain(self) -> list[str]:
        chain = [self.provider]
        for prov in self.settings.ai_fallback_providers:
            prov = prov.strip().lower()
            if prov not in chain and self._provider_configured(prov):
                chain.append(prov)
        return chain

    def _model_for_fallback(self, prov: str) -> str:
        if prov == PROVIDER_GEMINI:
            return self.settings.gemini_model
        if prov == PROVIDER_OPENAI:
            return self.settings.openai_model
        return DEFAULT_MODELS[prov]

    @contextmanager
    def _using(self, prov: str):
        """Temporarily act as ``prov`` (fallback providers use their own model)."""
        orig_provider, orig_model = self.provider, self.model
        if prov != self._primary_provider:
            self.provider = prov
            self.model = self._model_for_fallback(prov)
        try:
            yield
        finally:
            self.provider, self.model = orig_provider, orig_model

    def _mark_unavailable(self, prov: str, err: Exception) -> None:
        if prov in self.unavailable:
            return
        reason = scrub_secrets(str(err))[:160]
        self.unavailable[prov] = reason
        log.error("ai_provider_unavailable", provider=prov, error=reason)

    def _complete_one(
        self,
        prov: str,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        retries: int,
        effort: str | None,
        seed: int | None,
    ) -> str:
        """Retry loop for one provider; raises when it cannot answer."""
        # Throttle requests to avoid rate limits on free tiers
        is_primary = prov == self._primary_provider
        if is_primary and self._min_call_interval > 0:
            elapsed = time.time() - self._last_call_time
            if elapsed < self._min_call_interval:
                time.sleep(self._min_call_interval - elapsed)

        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                result = self._dispatch(
                    prov, prompt, system, max_tokens, temperature, effort, seed
                )
                self._last_call_time = time.time()
                self.call_count += 1
                if is_primary:
                    self._consecutive_429s = 0
                    if self._min_call_interval > self._base_call_interval:
                        self._min_call_interval = max(
                            self._base_call_interval,
                            self._min_call_interval * 0.8,
                        )
                return result
            except Exception as e:
                last_err = e
                err_class = self._classify_error(str(e).lower())

                if err_class == "auth":
                    log.error(
                        "ai_auth_error", provider=prov, error=scrub_secrets(str(e))
                    )
                    raise
                elif err_class == "rate_limit":
                    if is_primary:
                        self._consecutive_429s += 1
                        if self._base_call_interval > 0:
                            self._min_call_interval = min(
                                15.0,
                                self._base_call_interval + self._consecutive_429s * 2.0,
                            )
                    wait = self._rate_limit_wait(e, attempt)
                    log.warning(
                        "ai_rate_limited",
                        provider=prov,
                        wait=wait,
                        attempt=attempt + 1,
                        interval=self._min_call_interval,
                    )
                    if attempt < retries - 1:
                        time.sleep(wait)
                elif err_class == "server":
                    wait = 2**attempt
                    log.warning("ai_server_error", wait=wait, attempt=attempt + 1)
                    if attempt < retries - 1:
                        time.sleep(wait)
                else:
                    log.error(
                        "ai_api_error",
                        error=scrub_secrets(str(e)),
                        attempt=attempt + 1,
                    )
                    if attempt == retries - 1:
                        raise
                    time.sleep(1)
        raise last_err or RuntimeError("AI completion failed after retries")

    def _dispatch(
        self,
        prov: str,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        effort: str | None,
        seed: int | None,
    ) -> str:
        if prov == PROVIDER_ANTHROPIC:
            return self._complete_anthropic(prompt, system, max_tokens, temperature)
        if prov == PROVIDER_GEMINI:
            return self._complete_gemini(
                prompt, system, max_tokens, temperature, effort, seed=seed
            )
        if prov == PROVIDER_GROQ:
            base, key = API_URLS[PROVIDER_GROQ], self.settings.groq_api_key
        elif prov == PROVIDER_OPENROUTER:
            base, key = API_URLS[PROVIDER_OPENROUTER], self.settings.openrouter_api_key
        elif prov == PROVIDER_OPENAI:
            base = (
                self.settings.openai_base_url.rstrip("/") or API_URLS[PROVIDER_OPENAI]
            )
            key = self.settings.openai_api_key
        elif prov == PROVIDER_OLLAMA:
            return self._complete_ollama(
                prompt, system, max_tokens, temperature, seed=seed
            )
        else:
            raise ValueError(f"Unknown provider: {prov}")
        return self._complete_openai_compat(
            base, key, prompt, system, max_tokens, temperature, seed=seed, effort=effort
        )

    @staticmethod
    def _rate_limit_wait(err: Exception, attempt: int) -> float:
        """Backoff for a 429: honor Retry-After if present, else exponential + jitter."""
        retry_after = None
        response = getattr(err, "response", None)
        if response is not None:
            raw = response.headers.get("retry-after", "")
            try:
                retry_after = max(0.0, float(raw))
            except (TypeError, ValueError):
                try:
                    when = parsedate_to_datetime(str(raw))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    retry_after = max(
                        0.0, (when - datetime.now(timezone.utc)).total_seconds()
                    )
                except (TypeError, ValueError, IndexError):
                    retry_after = None
        base = 2 ** (attempt + 1)
        wait = retry_after if retry_after is not None else base
        return min(MAX_RETRY_AFTER, wait + random.uniform(0, 1))

    @staticmethod
    def _classify_error(err_str: str) -> str:
        """Classify an API error for retry decisions."""
        if (
            "401" in err_str
            or "403" in err_str
            or "unauthorized" in err_str
            or "forbidden" in err_str
        ):
            return "auth"
        if "rate" in err_str or "429" in err_str:
            return "rate_limit"
        if (
            "500" in err_str
            or "502" in err_str
            or "503" in err_str
            or "server" in err_str
        ):
            return "server"
        return "other"

    def _complete_anthropic(
        self, prompt: str, system: str, max_tokens: int, temperature: float
    ) -> str:
        """Complete using Anthropic Claude API."""

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
        }
        if system:
            kwargs["system"] = system

        response = self._anthropic.messages.create(**kwargs)
        text = response.content[0].text
        log.debug(
            "ai_completion",
            provider="anthropic",
            model=self.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        return text

    def _complete_gemini(
        self,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        effort: str | None = None,
        seed: int | None = None,
    ) -> str:
        """Complete using Google Gemini API."""
        url = f"{API_URLS[PROVIDER_GEMINI]}/models/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self.settings.gemini_api_key,
            "Content-Type": "application/json",
        }

        contents = []
        if system:
            contents.append({"role": "user", "parts": [{"text": system}]})
            contents.append(
                {
                    "role": "model",
                    "parts": [
                        {"text": "Understood. I will follow these instructions."}
                    ],
                }
            )
        contents.append({"role": "user", "parts": [{"text": prompt}]})

        payload = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": max_tokens,
                "temperature": temperature,
            },
        }

        if seed is not None:
            payload["generationConfig"]["seed"] = seed

        budget = GEMINI_THINKING_BUDGETS.get((effort or "").lower())
        if budget is not None:
            payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": budget}

        resp = self._http.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

        candidates = data.get("candidates")
        if not candidates:
            raise RuntimeError(
                f"Gemini returned no candidates: {data.get('promptFeedback', data)}"
            )
        text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
        if not text:
            raise RuntimeError(f"Gemini returned empty response: {candidates[0]}")
        usage = data.get("usageMetadata", {})
        log.debug(
            "ai_completion",
            provider="gemini",
            model=self.model,
            input_tokens=usage.get("promptTokenCount", 0),
            output_tokens=usage.get("candidatesTokenCount", 0),
        )
        return text

    def _complete_openai_compat(
        self,
        base_url: str,
        api_key: str,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        seed: int | None = None,
        effort: str | None = None,
    ) -> str:
        """Complete using OpenAI-compatible API (Groq, OpenRouter, etc.)."""
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if self.provider == PROVIDER_OPENAI:
            # Current OpenAI models take max_completion_tokens; reasoning models
            # reject max_tokens and non-default temperature.
            payload["max_completion_tokens"] = max_tokens
            if self.model.lower().startswith(("gpt-4", "gpt-3")):
                payload["temperature"] = temperature
        else:
            payload["max_tokens"] = max_tokens
            payload["temperature"] = temperature
        if seed is not None:
            payload["seed"] = seed
        if base_url == API_URLS[PROVIDER_GROQ] and self.model.lower().startswith(
            GROQ_REASONING_PREFIXES
        ):
            level = (effort or "").lower()
            payload["reasoning_effort"] = (
                level if level in GROQ_REASONING_EFFORTS else "low"
            )
            budget = min(GROQ_MAX_OUTPUT_TOKENS, max_tokens + GROQ_REASONING_HEADROOM)
            # provider=openai pointed at Groq sends max_completion_tokens; keep
            # a single token field either way.
            payload[
                "max_completion_tokens"
                if self.provider == PROVIDER_OPENAI
                else "max_tokens"
            ] = budget

        resp = self._http.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

        choices = data.get("choices")
        if not choices:
            raise RuntimeError(f"API returned no choices: {data.get('error', data)}")
        text = choices[0].get("message", {}).get("content", "")
        if not text:
            raise RuntimeError(f"API returned empty response: {choices[0]}")
        usage = data.get("usage", {})
        log.debug(
            "ai_completion",
            provider=self.provider,
            model=self.model,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )
        return text

    def _complete_ollama(
        self,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        seed: int | None = None,
    ) -> str:
        """Complete using local Ollama instance."""
        url = f"{self._ollama_url}/api/chat"

        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {
                "num_predict": max_tokens,
                "temperature": temperature,
            },
        }

        if seed is not None:
            payload["options"]["seed"] = seed

        timeout = self.settings.agent.ollama_request_timeout
        resp = self._http.post(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()

        text = data.get("message", {}).get("content", "")
        if not text:
            raise RuntimeError(f"Ollama returned empty response: {data}")
        log.debug(
            "ai_completion",
            provider="ollama",
            model=self.model,
        )
        return text
