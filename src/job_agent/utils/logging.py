"""Structured logging setup with structlog."""

from __future__ import annotations

import io
import logging
import re
import sys

import structlog

_REDACTED = "[REDACTED]"


def safe_url(url: str | None, limit: int = 120) -> str:
    """URL reduced to scheme://host/path: no query string, fragment or userinfo.

    Browser URLs can carry tokens in the query or fragment, so anything that
    is logged or shown to the user goes through this first.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "[unparseable url]"
    if not host:
        return (str(url or "").split("?", 1)[0].split("#", 1)[0])[:limit]
    return f"{parts.scheme}://{host}{port}{parts.path}"[:limit]


_SECRET_PATTERNS = [
    # ?key=... / &api_key=... / token=... in URLs or messages
    re.compile(r"(?i)((?:[?&]|\b)(?:api[_-]?key|key|token|access_token)=)[^&\s'\"]+"),
    re.compile(
        r"(?i)((?:x-goog-api-key|authorization)['\"]?\s*[:=]\s*['\"]?(?:bearer\s+)?)[^\s'\",}]+"
    ),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
    # Well-known key shapes (Google, Groq, OpenRouter/OpenAI/Anthropic style)
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bgsk_[0-9A-Za-z]{16,}"),
    re.compile(r"\bsk-[0-9A-Za-z_\-]{16,}"),  # OpenAI sk-, sk-proj-, sk-or-, sk-ant-
]
_known_secrets: set[str] = set()


def register_secrets(*values: str) -> None:
    """Register literal secret values to be redacted from all log output."""
    for v in values:
        if v and len(v) >= 6:
            _known_secrets.add(v)


def scrub_secrets(text: str) -> str:
    """Redact API keys/tokens from a string."""
    for secret in _known_secrets:
        text = text.replace(secret, _REDACTED)
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            text = pat.sub(lambda m: m.group(1) + _REDACTED, text)
        else:
            text = pat.sub(_REDACTED, text)
    return text


def _scrub_value(v):
    """Recursively redact secrets, preserving dict/list/tuple structure."""
    if isinstance(v, str):
        return scrub_secrets(v)
    if isinstance(v, dict):
        return {_scrub_value(k): _scrub_value(val) for k, val in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        items = [_scrub_value(i) for i in v]
        return items if isinstance(v, (set, frozenset)) else type(v)(items)
    if v is None or isinstance(v, (int, float, bool)):
        return v
    return scrub_secrets(str(v))


def scrub_event_dict(_logger, _method, event_dict):
    """structlog processor: redact secrets in every value (recursively)."""
    for k, v in list(event_dict.items()):
        event_dict[k] = _scrub_value(v)
    return event_dict


def _scrubbing_exception_formatter(sio, exc_info) -> None:
    """Render the traceback, then redact secrets from the rendered text."""
    buf = io.StringIO()
    structlog.dev.default_exception_formatter(buf, exc_info)
    sio.write(scrub_secrets(buf.getvalue()))


class SecretScrubFilter(logging.Filter):
    """Logging filter that redacts secrets from every record (incl. httpx)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, dict):  # structlog event, scrubbed by processor
            return True
        try:
            record.msg = scrub_secrets(record.getMessage())
            record.args = None
        except Exception:
            pass
        return True


def setup_logging(log_level: str = "INFO", json_output: bool = False) -> None:
    """Configure structlog with appropriate processors."""
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
    ]

    if json_output:
        renderer: structlog.types.Processor = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(
            colors=sys.stderr.isatty(),
            exception_formatter=_scrubbing_exception_formatter,
        )

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            *([structlog.processors.format_exc_info] if json_output else []),
            scrub_event_dict,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    handler.addFilter(SecretScrubFilter())

    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(getattr(logging, log_level.upper()))

    # Silence noisy libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("playwright").setLevel(logging.WARNING)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Get a named structlog logger."""
    return structlog.get_logger(name)


def bind_contextvars(**kwargs) -> None:
    """Bind key-value pairs to structlog context (propagates to all loggers)."""
    structlog.contextvars.bind_contextvars(**kwargs)


def unbind_contextvars(*keys: str) -> None:
    """Remove keys from structlog context."""
    structlog.contextvars.unbind_contextvars(*keys)


def clear_contextvars() -> None:
    """Clear all structlog context variables."""
    structlog.contextvars.clear_contextvars()
