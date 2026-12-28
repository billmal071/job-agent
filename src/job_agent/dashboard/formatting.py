"""Display helpers shared by dashboard templates (registered as Jinja filters)."""

from __future__ import annotations

import re
from datetime import datetime

# Statuses that are implied by the list the user is already looking at.
_IMPLIED_BY_FILTER = {
    "review": {"matched", "queued"},
    "new": {"matched"},
    "unscored": {"discovered"},
    "queued": {"queued"},
    "applied": {"applied"},
    "skipped": {"skipped", "rejected"},
    "all": {"discovered", "matched"},
}

_PREFIX = re.compile(r"^(?:the\s+)?candidate(?:'s|’s)?\s+", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CAVEAT = re.compile(
    r"\b(lacks?|lacking|missing|gaps?|uncertain\w*|concerns?|however|mismatch\w*|"
    r"no stated|not specified|unclear|exceeds?|exceed|limited|weak)\b",
    re.IGNORECASE,
)
_CAVEAT_PREFIX = re.compile(
    r"^(?:gaps?(?: include| are)?|however,?|but|although)\s*:?\s*", re.IGNORECASE
)


def clean_title(title: str | None) -> str:
    """Collapse titles scraped twice ("X (Remote) X (Remote)") into one."""
    text = " ".join((title or "").split())
    words = text.split(" ")
    n = len(words)
    if n >= 2 and n % 2 == 0 and words[: n // 2] == words[n // 2 :]:
        return " ".join(words[: n // 2])
    # Same, but the second copy is cut off after the shared prefix.
    half = len(text) // 2
    if len(text) > 12 and text[:half].strip() == text[half:].strip():
        return text[:half].strip()
    return text


def _shorten(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "…"


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def reason_parts(reasoning: str | None) -> dict[str, str]:
    """Split an AI rationale into the deciding reason and one caveat.

    The model tends to open with "The candidate's ..." boilerplate; strip it so
    the first words carry information, and surface the first stated gap.
    """
    text = " ".join((reasoning or "").split())
    if not text:
        return {"lead": "", "caveat": ""}
    sentences = [s for s in _SENTENCE_SPLIT.split(text) if s]
    lead = _PREFIX.sub("", sentences[0]).rstrip(".")
    caveat = ""
    # A trailing ", but ..." clause on the lead is the caveat.
    m = re.search(r",?\s+(?:but|although|though)\s+(.+)$", lead, re.IGNORECASE)
    if m and _CAVEAT.search(m.group(1)):
        caveat = m.group(1)
        lead = lead[: m.start()]
    if not caveat:
        for s in sentences[1:]:
            if _CAVEAT.search(s):
                caveat = s
                break
    caveat = _CAVEAT_PREFIX.sub("", caveat.rstrip(".")).strip()
    return {
        "lead": _shorten(_upper_first(lead), 150),
        "caveat": _shorten(_upper_first(caveat), 110),
    }


# API-source jobs are applied by hand, so their "queued" state is never implied
# by the list: it is the persistent "I opened this, now finish it" marker.
# QUEUED is also where the pipeline puts new API-source jobs, so the label
# must not claim the posting was opened.
_MANUAL_LABELS = {
    "queued": "Manual apply",
    "approved": "Manual apply",
    "auto_approved": "Manual apply",
}


def status_tag(job, status_filter: str | None) -> str:
    """Status label to show on a card, or "" when the list already says it."""
    from job_agent.platforms.api.base import is_api_platform

    status = getattr(job.status, "value", str(job.status))
    platform = getattr(
        getattr(job, "platform", ""), "value", str(getattr(job, "platform", ""))
    )
    if is_api_platform(platform) and status in _MANUAL_LABELS:
        return _MANUAL_LABELS[status]
    if status in _IMPLIED_BY_FILTER.get(status_filter or "all", set()):
        return ""
    return status.replace("_", " ")


def duration_label(run) -> str:
    """Human duration for a run: "2h 38m", "52m", "45s"; "" when unknowable.

    Runs killed mid-flight are marked failed later (sometimes months later), so
    wall-clock finished-started would be meaningless for them.
    """
    started: datetime | None = run.started_at
    finished: datetime | None = run.finished_at
    status = getattr(run.status, "value", str(run.status))
    if status == "running" or not started or not finished:
        return ""
    if status == "failed" and (run.error_message or "").startswith("Interrupted"):
        return ""
    secs = int((finished - started).total_seconds())
    if secs < 0:
        return ""
    return humanize_seconds(secs)


def humanize_seconds(secs: int) -> str:
    if secs < 60:
        return f"{secs}s"
    minutes, seconds = divmod(secs, 60)
    if minutes < 60:
        return f"{minutes}m" if seconds < 30 else f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


RUN_KIND_LABELS = {
    "pipeline": "Search and apply",
    "discover": "Search only",
    "apply_approved": "Apply approved",
}


def run_kind(run) -> str:
    """What started a run, for display ("Search only", "Apply approved"...)."""
    kind = getattr(run, "kind", "") or "pipeline"
    return RUN_KIND_LABELS.get(kind, kind.replace("_", " ").capitalize())


def profile_label(value: str) -> str:
    """Profile file name for display; runs store the full path they used."""
    from pathlib import PurePath

    return PurePath(value or "").name or (value or "")


RUN_REASON_MAX = 90


def run_reason(run) -> str:
    """Failure reason for a FAILED / "completed with errors" run, else "".

    Interrupted runs say so in their badge already. For "Completed with N
    errors; detail" only the detail is returned (the badge shows the count).
    """
    status = getattr(run.status, "value", str(run.status))
    msg = (run.error_message or "").strip()
    if not msg:
        return ""
    if status == "failed" and not msg.startswith("Interrupted"):
        return msg
    if status == "completed" and msg.startswith("Completed with"):
        _, _, detail = msg.partition(";")
        return detail.strip()
    return ""


def run_message_items(message: str) -> list[str]:
    """Split "Completed with 2 warnings; a; b" into its headline and notes.

    Only the "Completed with" / "N applications failed" summaries are lists;
    any other message (e.g. a single error) stays one item.
    """
    msg = (message or "").strip()
    head, sep, rest = msg.partition("; ")
    if not sep or not (
        head.startswith("Completed with") or head.endswith(("failed", "failed;"))
    ):
        return [msg] if msg else []
    return [head] + [p.strip() for p in rest.split("; ") if p.strip()]


def truncate_reason(text: str, limit: int = RUN_REASON_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def register(app) -> None:
    env = app.jinja_env
    env.filters["clean_title"] = clean_title
    env.filters["reason_parts"] = reason_parts
    env.filters["duration"] = duration_label
    env.filters["run_reason"] = run_reason
    env.filters["run_kind"] = run_kind
    env.filters["profile_label"] = profile_label
    env.filters["run_message_items"] = run_message_items
    env.filters["truncate_reason"] = truncate_reason
    env.globals["status_tag"] = status_tag
