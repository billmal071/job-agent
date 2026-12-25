"""Pipeline-facing alert collector: batches events and sends them safely.

Usage: create an AlertCollector per run, ``add`` events *after* the DB commit,
then ``flush`` once at the end. flush never raises and is bounded in time.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass

from job_agent.config import Settings
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

MAX_FAILURE_ALERTS_PER_FLUSH = 5
MAX_FAILURE_ALERTS_PER_HOUR = 20
TOP_N = 3
FLUSH_TIMEOUT_SECONDS = 20

_failure_times: deque[float] = deque()
_failure_lock = threading.Lock()


@dataclass(frozen=True)
class JobAlert:
    kind: str  # "queued" | "auto_applied" | "failed"
    job_id: int
    title: str
    company: str
    platform: str
    url: str
    score: float | None = None
    error: str = ""

    @classmethod
    def from_job(
        cls,
        kind: str,
        job,
        score: float | None = None,
        error: str = "",
    ) -> JobAlert:
        if score is None and getattr(job, "match_result", None) is not None:
            score = job.match_result.score
        platform = getattr(job.platform, "value", str(job.platform))
        return cls(
            kind=kind,
            job_id=job.id,
            title=job.title,
            company=job.company,
            platform=platform,
            url=job.url or "",
            score=score,
            error=error[:200],
        )


def dashboard_base_url(settings: Settings) -> str:
    host = settings.dashboard.host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{settings.dashboard.port}"


def _line(a: JobAlert, base: str) -> str:
    score = f" [{a.score:.2f}]" if a.score is not None else ""
    parts = [f"{a.title} @ {a.company} ({a.platform}){score}"]
    if a.url:
        parts.append(f"  {a.url}")
    parts.append(f"  {base}/jobs/{a.job_id}")
    return "\n".join(parts)


def _digest(
    alerts: list[JobAlert], base: str, noun: str, page: str, one: str = ""
) -> tuple[str, str]:
    """``noun`` labels a count ("3 applications submitted"); ``one`` a single
    event ("Application submitted: ...")."""
    ranked = sorted(
        alerts, key=lambda a: a.score if a.score is not None else -1.0, reverse=True
    )
    n = len(alerts)
    top = ranked[:TOP_N]
    if n == 1:
        title = f"{one or noun}: {top[0].title} @ {top[0].company}"
        body = _line(top[0], base)
    else:
        title = f"{n} {noun}"
        body = f"Top {len(top)}:\n" + "\n".join(_line(a, base) for a in top)
    body += f"\n\nDashboard: {base}{page}"
    return title, body


def _failure_message(a: JobAlert, base: str) -> tuple[str, str]:
    title = f"Application failed: {a.title} @ {a.company}"
    body = _line(a, base)
    if a.error:
        body += f"\nReason: {a.error}"
    return title, body


def _allow_failure_alerts(wanted: int) -> int:
    """Hourly sliding-window limit across runs; returns how many may be sent."""
    now = time.monotonic()
    with _failure_lock:
        while _failure_times and now - _failure_times[0] > 3600:
            _failure_times.popleft()
        allowed = max(0, min(wanted, MAX_FAILURE_ALERTS_PER_HOUR - len(_failure_times)))
        for _ in range(allowed):
            _failure_times.append(now)
        return allowed


class AlertCollector:
    """Collects job events during a run; sends batched alerts on flush()."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._alerts: list[JobAlert] = []
        # (title, detail) of a whole-run failure; at most one per collector.
        self._run_failure: tuple[str, str] | None = None

    def add_run_failure(self, title: str, detail: str = "") -> None:
        """Record that the whole run failed (e.g. AI provider unavailable).

        Sent as a single "failed" alert on flush, however often it is called.
        """
        if self._run_failure is None:
            self._run_failure = (title[:120], detail[:500])

    def add(self, alert: JobAlert) -> None:
        self._alerts.append(alert)

    def add_job(
        self, kind: str, job, score: float | None = None, error: str = ""
    ) -> None:
        """Record an event; never raises (e.g. detached/odd ORM objects)."""
        try:
            self._alerts.append(JobAlert.from_job(kind, job, score, error))
        except Exception as e:
            log.warning("alert_collect_failed", error=type(e).__name__)

    def _messages(self) -> list[tuple[str, str, str]]:
        """Build (event_type, title, body) messages from collected alerts."""
        base = dashboard_base_url(self.settings)
        out: list[tuple[str, str, str]] = []

        if self._run_failure is not None:
            title, detail = self._run_failure
            out.append(
                (
                    "failed",
                    f"Run failed: {title}",
                    f"{detail}\n\nDashboard: {base}/runs/".strip(),
                )
            )

        queued = [a for a in self._alerts if a.kind == "queued"]
        if queued:
            t, b = _digest(
                queued, base, "new matches to review", "/queue/", "New match to review"
            )
            out.append(("queued", t, b))

        applied = [a for a in self._alerts if a.kind == "auto_applied"]
        if applied:
            t, b = _digest(
                applied,
                base,
                "applications submitted",
                "/applications/",
                "Application submitted",
            )
            out.append(("auto_applied", t, b))

        failed = [a for a in self._alerts if a.kind == "failed"]
        if failed:
            cap = min(len(failed), MAX_FAILURE_ALERTS_PER_FLUSH)
            allowed = _allow_failure_alerts(cap)
            for a in failed[:allowed]:
                t, b = _failure_message(a, base)
                out.append(("failed", t, b))
            suppressed = len(failed) - allowed
            if suppressed > 0 and allowed > 0:
                out.append(
                    (
                        "failed",
                        f"{suppressed} more application failures",
                        f"Further failures suppressed (rate limit). See {base}/applications/",
                    )
                )
        return out

    def flush(self) -> None:
        """Send collected alerts. Never raises; bounded by FLUSH_TIMEOUT_SECONDS."""
        if not self._alerts and self._run_failure is None:
            return
        try:
            messages = self._messages()
        except Exception as e:
            log.error("alert_build_failed", error=type(e).__name__)
            return
        finally:
            self._alerts = []
            self._run_failure = None

        if not messages:
            return

        from job_agent.notifications import notify_all

        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notify")
        try:

            def _send_all() -> None:
                for event_type, title, body in messages:
                    try:
                        notify_all(self.settings, title, body, event_type)
                    except Exception as e:
                        log.error("alert_send_failed", error=type(e).__name__)

            fut = pool.submit(_send_all)
            done, _ = wait([fut], timeout=FLUSH_TIMEOUT_SECONDS)
            if not done:
                log.warning("alert_flush_timeout")
        except Exception as e:
            log.error("alert_flush_failed", error=type(e).__name__)
        finally:
            pool.shutdown(wait=False)
