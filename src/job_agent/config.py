"""Configuration loading with Pydantic settings (env → YAML → defaults)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import AliasChoices, BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentConfig(BaseModel):
    activity_start_hour: int = 8
    activity_end_hour: int = 23
    schedule_interval: int = 60
    dry_run: bool = False
    ai_request_timeout: int = 60  # seconds for AI API requests
    ollama_request_timeout: int = 120  # seconds for local Ollama requests


class MatchingConfig(BaseModel):
    auto_apply_threshold: float = 0.80
    review_threshold: float = 0.70
    model: str = ""
    # Global AI budget per run, shared across all platforms (see default.yaml)
    max_ai_calls_per_run: int = 20
    # Gemini thinking effort for matching: off | low | medium | high | default
    # ("default" leaves the model's dynamic thinking untouched). Ignored by
    # other providers.
    thinking_effort: str = "low"


class DiscoveryConfig(BaseModel):
    """Cheap filters applied before an AI call is spent."""

    # Drop near-duplicate postings (company + normalised title + location),
    # within a run, across platforms and against stored jobs.
    dedupe: bool = True
    # Skip Staff+/Principal/Director/VP roles far above profile
    # search.experience_level (needs that profile field).
    seniority_filter: bool = True
    # A title is skipped when its level rank >= profile rank + margin
    # (entry/junior 0, mid 1, senior 2, lead 3; staff 4, principal 5,
    # director 6, vp 7, c-level 8). Margin 3: mid skips Staff+, senior skips
    # Principal+.
    seniority_margin: int = 3
    # Skip region-restricted roles (e.g. "US only", "Asia only") when the
    # profile's search.country / search.work_authorization is not eligible.
    region_filter: bool = True
    # Skip on-site (incl. hybrid) jobs located in a country other than the
    # profile's search.country, and remote roles tied to a foreign place
    # ("Remote in Orlando, FL"). Opt countries in with the profile's
    # search.relocation_ok / search.relocation_countries.
    foreign_location_filter: bool = True
    # Skip when the job text mentions none of the profile's skills.
    skill_prefilter: bool = True
    # Descriptions shorter than this are too thin for the skill pre-filter.
    min_description_chars: int = 200
    # Also skip (without AI) jobs whose description is missing/too short.
    skip_short_descriptions: bool = False
    # Wall-clock cap for loading one keyless API source's feed (sources are
    # fetched concurrently; a slow one is dropped, the others carry on).
    source_timeout_seconds: int = 90


class ResumeConfig(BaseModel):
    master_resume: str = "config/resumes/master.pdf"
    cover_letter_tone: str = "professional"
    use_latex: bool = False  # Opt-in: use LaTeX for PDF generation (requires texlive)
    default_cover_note: str = (
        "I'm excited about this opportunity and believe my skills "
        "are a strong match. Please see my attached resume for details."
    )


class PlatformConfig(BaseModel):
    enabled: bool = False
    max_requests_per_minute: int = 5
    max_applications_per_day: int = 30
    session_duration_minutes: int = 45
    cooldown_minutes: int = 20
    max_connections_per_day: int = 0
    use_camoufox: bool | None = None
    use_cdp: bool | None = None
    # API-only sources: company board slugs (Greenhouse/Lever/Ashby)
    companies: list[str] = Field(default_factory=list)
    # API-only sources: feed categories (We Work Remotely)
    categories: list[str] = Field(default_factory=list)


class PlatformsConfig(BaseModel):
    linkedin: PlatformConfig = PlatformConfig(
        enabled=True,
        max_requests_per_minute=3,
        max_applications_per_day=25,
        max_connections_per_day=20,
        session_duration_minutes=45,
        cooldown_minutes=30,
    )
    indeed: PlatformConfig = PlatformConfig(
        max_requests_per_minute=5,
        max_applications_per_day=40,
        session_duration_minutes=60,
        use_camoufox=False,
        use_cdp=True,
    )
    glassdoor: PlatformConfig = PlatformConfig(
        max_requests_per_minute=4,
        max_applications_per_day=30,
        session_duration_minutes=60,
        use_camoufox=False,
        use_cdp=True,
    )
    ziprecruiter: PlatformConfig = PlatformConfig(
        max_requests_per_minute=5,
        max_applications_per_day=40,
        session_duration_minutes=60,
        cooldown_minutes=20,
    )
    dice: PlatformConfig = PlatformConfig(
        max_requests_per_minute=4,
        max_applications_per_day=35,
        session_duration_minutes=60,
        cooldown_minutes=20,
    )
    wellfound: PlatformConfig = PlatformConfig(
        max_requests_per_minute=3,
        max_applications_per_day=20,
        session_duration_minutes=45,
        cooldown_minutes=25,
    )
    greenhouse: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=30,
        cooldown_minutes=30,
    )
    lever: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=30,
        cooldown_minutes=30,
    )
    ashby: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=30,
        cooldown_minutes=30,
    )
    remotive: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=2,
        cooldown_minutes=30,
    )
    arbeitnow: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=20,
        cooldown_minutes=30,
    )
    remoteok: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=1,
        cooldown_minutes=30,
    )
    weworkremotely: PlatformConfig = PlatformConfig(
        enabled=False,
        max_requests_per_minute=2,
        cooldown_minutes=30,
        categories=["remote-programming-jobs"],
    )


class BrowserConfig(BaseModel):
    headless: bool = True
    state_dir: str = "~/.job-agent/browser_state"
    proxy: str | None = None
    use_camoufox: bool = True
    cdp_url: str = "http://localhost:9222"
    viewport_width: int = 1920
    viewport_height: int = 1080


class EmailNotificationConfig(BaseModel):
    enabled: bool = False
    triggers: list[str] = Field(default_factory=lambda: ["failed"])


class WebhookNotificationConfig(BaseModel):
    enabled: bool = False
    triggers: list[str] = Field(
        default_factory=lambda: ["auto_applied", "queued", "failed"]
    )


class TelegramNotificationConfig(BaseModel):
    enabled: bool = False
    triggers: list[str] = Field(
        default_factory=lambda: ["queued", "failed", "auto_applied"]
    )


class DiscordNotificationConfig(BaseModel):
    enabled: bool = False
    triggers: list[str] = Field(
        default_factory=lambda: ["queued", "failed", "auto_applied"]
    )


class NotificationsConfig(BaseModel):
    email: EmailNotificationConfig = EmailNotificationConfig()
    webhook: WebhookNotificationConfig = WebhookNotificationConfig()
    telegram: TelegramNotificationConfig = TelegramNotificationConfig()
    discord: DiscordNotificationConfig = DiscordNotificationConfig()


class DashboardConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 5000
    debug: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JOB_AGENT_",
        populate_by_name=True,
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # AI provider: anthropic, gemini, groq, openrouter, openai, ollama
    ai_provider: str = "gemini"

    # API keys from environment (set the one for your chosen provider)
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    # Gemini model id (also used for the Groq fallback). Google retires model
    # ids regularly; override with JOB_AGENT_GEMINI_MODEL when needed.
    gemini_model: str = "gemini-flash-latest"
    # Providers tried, in order, when the primary fails or rejects its key
    # (401/403). Only those with credentials are used; add "ollama" to include
    # a local model (no key needed) or "anthropic".
    ai_fallback_providers: list[str] = Field(
        default_factory=lambda: ["gemini", "openai", "openrouter"]
    )
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    # OpenAI: JOB_AGENT_OPENAI_API_KEY or the standard OPENAI_API_KEY.
    # The prefixed key wins; empty values never shadow a non-empty one.
    openai_api_key: str = ""
    openai_api_key_std: str = Field(default="", validation_alias="OPENAI_API_KEY")
    # NOT validated against a real OpenAI key: confirm this id exists for your
    # account (GET /v1/models) and override with JOB_AGENT_OPENAI_MODEL.
    openai_model: str = "gpt-6-luna"
    # Override for Azure/proxy/compatible gateways (must expose /chat/completions).
    openai_base_url: str = "https://api.openai.com/v1"

    flask_secret_key: str = "change-me"
    database_url: str = ""

    # SMTP settings
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    notification_email: str = ""

    # Webhooks
    slack_webhook_url: str = ""
    discord_webhook_url: str = ""

    # Telegram
    telegram_bot_token: str = Field(
        default="",
        validation_alias=AliasChoices(
            "JOB_AGENT_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"
        ),
    )
    telegram_chat_id: str = Field(
        default="",
        validation_alias=AliasChoices("JOB_AGENT_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID"),
    )

    # Discord bot (for interactive slash commands)
    discord_bot_token: str = Field(
        default="",
        validation_alias=AliasChoices(
            "JOB_AGENT_DISCORD_BOT_TOKEN", "DISCORD_BOT_TOKEN"
        ),
    )
    discord_application_id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "JOB_AGENT_DISCORD_APPLICATION_ID", "DISCORD_APPLICATION_ID"
        ),
    )
    discord_public_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "JOB_AGENT_DISCORD_PUBLIC_KEY", "DISCORD_PUBLIC_KEY"
        ),
    )

    # Ollama
    ollama_url: str = "http://localhost:11434"

    # Proxy
    proxy_url: str = ""

    # Nested config from YAML
    agent: AgentConfig = AgentConfig()
    matching: MatchingConfig = MatchingConfig()
    resume: ResumeConfig = ResumeConfig()
    discovery: DiscoveryConfig = DiscoveryConfig()
    platforms: PlatformsConfig = PlatformsConfig()
    browser: BrowserConfig = BrowserConfig()
    notifications: NotificationsConfig = NotificationsConfig()
    dashboard: DashboardConfig = DashboardConfig()

    def model_post_init(self, __context) -> None:
        """Wire top-level proxy_url into browser.proxy if not already set."""
        if self.proxy_url and not self.browser.proxy:
            self.browser.proxy = self.proxy_url

    @property
    def data_dir(self) -> Path:
        path = Path.home() / ".job-agent"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @model_validator(mode="after")
    def _fallback_openai_key(self) -> "Settings":
        if not self.openai_api_key and self.openai_api_key_std:
            self.openai_api_key = self.openai_api_key_std
        return self

    @property
    def db_path(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{self.data_dir / 'agent.db'}"


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override into base."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _strip_env_overridden_keys(
    yaml_data: dict[str, Any],
    override_keys: set[str] | None = None,
    prefix: str = "JOB_AGENT_",
) -> dict[str, Any]:
    """Remove YAML keys that have a corresponding env var or .env entry set.

    This ensures env vars and .env file values always take precedence over
    YAML values, since Pydantic treats explicit kwargs as higher priority
    than its env/.env sources.
    """
    import os

    if override_keys is None:
        override_keys = set(os.environ)
    override_keys = {k.upper() for k in override_keys}

    result = {}
    for key, value in yaml_data.items():
        env_key = f"{prefix}{key.upper()}"
        if isinstance(value, dict):
            # Recurse into nested dicts with nested delimiter
            nested = _strip_env_overridden_keys(value, override_keys, f"{env_key}__")
            if nested:
                result[key] = nested
        elif env_key not in override_keys:
            result[key] = value
    return result


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load settings from YAML config file, with env vars taking precedence."""
    import os

    from dotenv import dotenv_values

    yaml_data: dict[str, Any] = {}

    # Load default YAML
    default_path = Path("config/default.yaml")
    if default_path.exists():
        with open(default_path) as f:
            yaml_data = yaml.safe_load(f) or {}

    # Load override YAML if specified
    if config_path:
        override_path = Path(config_path)
        if override_path.exists():
            with open(override_path) as f:
                override = yaml.safe_load(f) or {}
            yaml_data = _deep_merge(yaml_data, override)

    # Strip keys that have process env or .env overrides so Pydantic uses
    # those values (which already take precedence over YAML in that order)
    dotenv_overrides = {k for k, v in dotenv_values(".env").items() if v is not None}
    override_keys = set(os.environ) | dotenv_overrides
    yaml_data = _strip_env_overridden_keys(yaml_data, override_keys)

    return Settings(**yaml_data)


def load_profile(profile_path: str | Path) -> dict[str, Any]:
    """Load a job search profile from YAML."""
    try:
        with open(profile_path) as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        problem = getattr(e, "problem", None) or "syntax error"
        raise ValueError(f"Profile {profile_path} is not valid YAML{where}: {problem}")
    if not data:
        raise ValueError(f"Profile {profile_path} is empty; start from example.yaml")
    if not isinstance(data, dict):
        raise ValueError(
            f"Profile {profile_path} must be a YAML mapping (key: value), "
            f"got {type(data).__name__}"
        )
    for section in ("personal", "search", "skills"):
        if data.get(section) is not None and not isinstance(data[section], dict):
            raise ValueError(
                f"Profile {profile_path}: '{section}' must be a mapping, "
                f"got {type(data[section]).__name__}"
            )
    return data
