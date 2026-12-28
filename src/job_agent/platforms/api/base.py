"""Shared base for API-only job sources (httpx, no browser, no login)."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from abc import abstractmethod
from typing import Any

import httpx

from job_agent.config import Settings
from job_agent.db.models import Platform
from job_agent.platforms.base import JobPosting, PlatformDriver
from job_agent.utils.logging import get_logger
from job_agent.utils.rate_limiter import RateLimiter

log = get_logger(__name__)

USER_AGENT = "job-agent/0.1 (personal job search tool; polls sparingly)"

# Platforms served by API-only drivers (no browser, no credentials).
API_PLATFORMS: frozenset[str] = frozenset(
    {
        "greenhouse",
        "lever",
        "ashby",
        "remotive",
        "arbeitnow",
        "remoteok",
        "weworkremotely",
    }
)


def is_api_platform(name: str) -> bool:
    return name in API_PLATFORMS


# Feeds are cached on disk for this long so repeated runs do not re-hit the
# (free, volunteer-run) APIs. Override with JOB_AGENT_FEED_CACHE_TTL (seconds,
# 0 disables) and JOB_AGENT_FEED_CACHE_DIR.
FEED_CACHE_TTL = 30 * 60


class _Payload:
    """Minimal response stand-in for a cached feed body."""

    def __init__(self, text: str):
        self.text = text

    def json(self):
        return json.loads(self.text)


def _cache_ttl() -> float:
    try:
        return float(os.environ.get("JOB_AGENT_FEED_CACHE_TTL", FEED_CACHE_TTL))
    except ValueError:
        return FEED_CACHE_TTL


_REMOTE_LOCATIONS = ("remote", "fully remote", "work from home", "wfh")
_WORLDWIDE = ("worldwide", "anywhere", "global", "world")
_RESTRICTED_ANYWHERE_RE = re.compile(
    r"\banywhere\s+(?:in|within|outside(?:\s+of)?|except|excluding|but)\s+(the\s+)?(?!world)"
)
_ESCAPED_TAG_RE = re.compile(
    r"&lt;(/?(?:p|div|br|li|ul|ol|h[1-6]|span|strong|em|b|i|u|a|table|tr|td)\b.*?)&gt;",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_DOUBLE_ENTITY_RE = re.compile(
    r"&amp;(#\d+;|#x[0-9a-fA-F]+;|[a-zA-Z][a-zA-Z0-9]{1,31};)"
)
_BLOCK_RE = re.compile(r"</?(p|div|br|li|ul|ol|h[1-6])\b[^>]*>", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t]+")


def _is_worldwide(loc: str) -> bool:
    if _RESTRICTED_ANYWHERE_RE.search(loc):
        loc = _RESTRICTED_ANYWHERE_RE.sub("", loc)
    return any(w in loc for w in _WORLDWIDE)


def parse_posted(value: Any) -> datetime | None:
    """Publication time from a feed as naive UTC, or None when unusable.

    Accepts ISO 8601 strings (with or without offset), RFC 2822 dates (RSS)
    and Unix epochs in seconds or milliseconds (int or digit string). A time
    in the future (clock skew, bad data) is clamped to now.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    dt: datetime | None = None
    try:
        if isinstance(value, (int, float)) or (
            isinstance(value, str) and value.strip().isdigit()
        ):
            n = float(value)
            if n > 1e11:  # milliseconds
                n /= 1000
            dt = datetime.fromtimestamp(n, tz=timezone.utc)
        elif isinstance(value, str):
            text = value.strip()
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                dt = parsedate_to_datetime(text)
        if dt is not None and dt.tzinfo is not None:
            # Inside the try: converting e.g. year 1 with an offset overflows.
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    if dt is None:
        return None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if dt.year < 2000:
        return None
    return min(dt, now)


def html_to_text(raw: str | None) -> str:
    """Convert (possibly entity-escaped) HTML to plain text."""
    if not raw:
        return ""
    text = raw
    if "&lt;" in text:
        # Entity-escaped HTML (Greenhouse, Arbeitnow, possibly mixed with real
        # tags): decode only escaped *HTML* tags so literals like
        # "&lt;vector&gt;" survive.
        text = _ESCAPED_TAG_RE.sub(lambda m: f"<{html.unescape(m.group(1))}>", text)
        # Entities inside escaped HTML arrive escaped twice ("&amp;nbsp;",
        # "&amp;mdash;"): undo the outer layer so one unescape below decodes
        # them, instead of leaving "&nbsp;" in the text.
        text = _DOUBLE_ENTITY_RE.sub(r"&\1", text)
    # Strip real tags first so escaped text like "&lt;vector&gt;" survives.
    text = _BLOCK_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = _WS_RE.sub(" ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


_REASON_RANK = {"keyword": 1, "remote": 2, "location": 3}


class ApiJobSource(PlatformDriver):
    """Base class for keyless HTTP API job sources.

    Subclasses implement :meth:`fetch` returning unfiltered postings; this
    class applies the user's query/location/remote preferences.
    """

    platform: Platform
    source_name: str = ""

    def __init__(
        self,
        settings: Settings,
        browser_manager: Any = None,
        client: httpx.Client | None = None,
    ):
        self.settings = settings
        cfg = getattr(settings.platforms, self.platform.value)
        self.config = cfg
        self.rate_limiter = RateLimiter(
            requests_per_minute=cfg.max_requests_per_minute,
            failure_threshold=3,
            cooldown_seconds=cfg.cooldown_minutes * 60,
        )
        self._client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        )
        self._cache: dict[tuple, Any] = {}
        self._cache_dir: Path | None = None
        self._parsed: list[JobPosting] | None = None
        # Why feed postings were dropped by the user's query/location/remote
        # preferences (summed over searches), for the 'found 0' explanation.
        self._rejected: dict[str, str] = {}
        self._accepted: set[str] = set()
        self.feed_size = 0
        self._by_url: dict[str, JobPosting] = {}
        # Partial failures worth telling the user (e.g. a mistyped board slug).
        self.source_warnings: list[str] = []

    # -- PlatformDriver API -------------------------------------------------

    def login(self, username: str = "", password: str = "") -> None:
        """No-op: these sources need no authentication."""

    def search_jobs(
        self,
        query: str,
        location: str = "",
        remote: bool = False,
        experience_level: str = "",
        limit: int = 25,
    ) -> list[JobPosting]:
        if limit <= 0:
            return []
        results: list[JobPosting] = []
        for p in self.fetch(query, location, remote, limit):
            reason = self._reject_reason(p, query, location, remote)
            if reason:
                # Keep the most telling reason per posting (location beats
                # remote beats keyword mismatch).
                prev = self._rejected.get(p.url)
                if prev is None or _REASON_RANK[reason] > _REASON_RANK[prev]:
                    self._rejected[p.url] = reason
                continue
            self._accepted.add(p.url)
            self._by_url[p.url] = p
            results.append(p)
            if len(results) >= limit:
                break
        return results

    def get_job_details(self, job_url: str) -> JobPosting:
        if job_url in self._by_url:
            return self._by_url[job_url]
        raise ValueError(f"Unknown job URL for {self.platform.value}: {job_url}")

    def apply(
        self,
        job: JobPosting,
        resume_path: str,
        cover_letter_path: str = "",
        answers: dict[str, str] | None = None,
    ) -> bool:
        """API sources cannot submit applications; leave for manual apply."""
        from job_agent.platforms.external_ats import detect_ats

        ats = detect_ats(job.url)
        log.info(
            "api_source_manual_apply",
            platform=self.platform.value,
            url=job.url,
            ats=ats.name if ats else None,
        )
        return False

    def is_already_applied(self, job: JobPosting) -> bool:
        return False

    def close(self) -> None:
        self._client.close()

    # -- Subclass hook ------------------------------------------------------

    @abstractmethod
    def fetch(
        self, query: str, location: str, remote: bool, limit: int
    ) -> list[JobPosting]:
        """Fetch postings from the source (unfiltered by preferences)."""

    # -- Helpers ------------------------------------------------------------

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        """Rate-limited GET with circuit breaker; raises on failure."""
        if not self.rate_limiter.wait():
            raise RuntimeError(f"{self.platform.value}: circuit breaker open")
        try:
            resp = self._client.get(url, params=params)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            # A missing/forbidden resource (e.g. a mistyped board slug) says
            # nothing about the service being down; do not trip the breaker.
            code = e.response.status_code
            if code in (429,) or code >= 500 or code == 408:
                self.rate_limiter.failure()
            raise
        except httpx.HTTPError:
            self.rate_limiter.failure()
            raise
        self.rate_limiter.success()
        return resp

    def _disk_path(self, key: tuple) -> Path | None:
        if _cache_ttl() <= 0:
            return None
        if self._cache_dir is None:
            env = os.environ.get("JOB_AGENT_FEED_CACHE_DIR")
            base = Path(env) if env else self.settings.data_dir / "cache" / "feeds"
            self._cache_dir = base
        digest = hashlib.sha256(repr(key).encode()).hexdigest()[:24]
        return self._cache_dir / f"{self.platform.value}-{digest}.json"

    def _get_cached(self, url: str, params: dict | None = None):
        """GET once per run per URL, backed by a short-TTL on-disk cache."""
        key = (url, tuple(sorted((params or {}).items())))
        if key in self._cache:
            return self._cache[key]
        path = self._disk_path(key)
        if path is not None:
            try:
                if time.time() - path.stat().st_mtime < _cache_ttl():
                    payload = _Payload(path.read_text(encoding="utf-8"))
                    self._cache[key] = payload
                    log.info("feed_cache_hit", platform=self.platform.value, url=url)
                    return payload
            except OSError:
                pass
        resp = self._get(url, params)
        payload = _Payload(resp.text)
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(resp.text, encoding="utf-8")
                tmp.replace(path)
            except OSError as e:  # cache is best-effort
                log.debug("feed_cache_write_failed", error=str(e))
        self._cache[key] = payload
        return payload

    def _feed(self, loader) -> list[JobPosting]:
        """Parse the source's feed once per instance (memoised)."""
        if self._parsed is None:
            self._parsed = loader()
            self.feed_size = len(self._parsed)
        return self._parsed

    def prefetch(self) -> int:
        """Load this source's whole feed (cached); returns postings fetched."""
        return len(self.fetch("", "", False, 0))

    def _attribute(self, description: str, url: str) -> str:
        """Append source attribution and a link to the original listing."""
        footer = f"Source: {self.source_name or self.platform.value} - {url}"
        return f"{description}\n\n{footer}".strip()

    @staticmethod
    def _token_in(token: str, haystack: str) -> bool:
        """Whole-token match so 'c++' does not match 'c#' and 'java' does not match 'javascript'."""
        return (
            re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9+#])", haystack)
            is not None
        )

    @staticmethod
    def _matches(p: JobPosting, query: str, location: str, remote: bool) -> bool:
        return not ApiJobSource._reject_reason(p, query, location, remote)

    def discovery_summary(self) -> str:
        """One-line explanation of what the user's filters removed."""
        if not self.feed_size or self._accepted:
            return ""  # nothing fetched, or matches existed (zero new = dedupe)
        counts: dict[str, int] = {}
        for url, reason in self._rejected.items():
            if url not in self._accepted:
                counts[reason] = counts.get(reason, 0) + 1
        label = {
            "location": "outside the location filter",
            "remote": "not remote",
            "keyword": "no keyword match",
        }
        parts = [f"{self.feed_size} postings in feed"]
        parts += [f"{counts[k]} {label[k]}" for k in label if counts.get(k)]
        return ", ".join(parts)

    @staticmethod
    def _reject_reason(p: JobPosting, query: str, location: str, remote: bool) -> str:
        """Empty when the posting matches, else "keyword", "remote" or "location"."""
        tags = " ".join(str(t) for t in p.extra.get("tags", []))
        haystack = f"{p.title} {tags}".lower()
        tokens = re.findall(r"[a-z0-9]+(?:\+\+|#)?", query.lower())
        if tokens and not all(ApiJobSource._token_in(t, haystack) for t in tokens):
            return "keyword"
        if remote and not p.remote:
            return "remote"
        if location:
            loc = p.location.lower()
            want = location.lower().strip()
            if want in _REMOTE_LOCATIONS:
                # "Remote" is a work mode, not a place.
                return "" if p.remote else "location"
            if want and re.search(
                rf"(?:except|excluding|outside(?:\s+of)?|not\s+in)\s+(?:the\s+)?"
                rf"[^.;]*(?<![a-z0-9]){re.escape(want)}(?![a-z0-9])",
                loc,
            ):
                return "location"
            if want and re.search(rf"(?<![a-z0-9]){re.escape(want)}(?![a-z0-9])", loc):
                return ""
            if p.remote and (
                not loc.strip() or loc.strip() == "remote" or _is_worldwide(loc)
            ):
                return ""
            return "location"
        return ""
