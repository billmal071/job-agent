"""Cheap pre-AI filters: seniority and region eligibility.

These run before an AI call is spent. Rules are deliberately conservative:
when the profile lacks the relevant fields, or a title/location is ambiguous,
the posting is kept. Both filters can be disabled via ``discovery`` config.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from job_agent.config import DiscoveryConfig
from job_agent.utils.geo import canonical_country, resolve_location
from job_agent.utils.job_text import (
    _HYBRID_RE,
    _WORLDWIDE_RE,
    detect_regions,
    mentions_remote,
)


@dataclass(frozen=True)
class Skip:
    """A reason to skip a posting without an AI score."""

    code: str
    reason: str
    # Country behind a "location" skip (for dry-run counts); "" otherwise.
    country: str = ""


# -- Seniority ---------------------------------------------------------------

# Rank of a level; the profile's rank + margin is the cut-off.
_PROFILE_RANKS = {
    "intern": 0,
    "entry": 0,
    "junior": 0,
    "mid": 1,
    "middle": 1,
    "intermediate": 1,
    "senior": 2,
    "lead": 3,
    "staff": 4,
    "principal": 5,
}

# (rank, label, pattern) checked highest rank first; first match wins.
_TITLE_LEVELS: list[tuple[int, str, re.Pattern[str]]] = [
    (
        8,
        "C-level",
        re.compile(
            r"\bchief\b(?!\s+of\s+staff)|\b(?:cto|ceo|cio|coo)\b",
            re.IGNORECASE,
        ),
    ),
    (7, "VP", re.compile(r"\bvp\b|\bvice[\s-]+president\b|\bsvp\b|\bevp\b", re.I)),
    (6, "Director", re.compile(r"\bdirector\b|\bhead\s+of\b", re.IGNORECASE)),
    (5, "Principal", re.compile(r"\bprincipal\b|\bdistinguished\b", re.IGNORECASE)),
    (
        4,
        "Staff+",
        re.compile(r"(?<!of )\bstaff\b(?!\s+(?:augmentation|nurse))", re.IGNORECASE),
    ),
]


def title_level(title: str) -> tuple[int, str] | None:
    """Detect a Staff+/Principal/Director/VP-class level in a title."""
    for rank, label, rx in _TITLE_LEVELS:
        if rx.search(title or ""):
            return rank, label
    return None


def check_seniority(title: str, experience_level: str, margin: int) -> Skip | None:
    """Skip titles far above the profile's level (e.g. Staff+ for a mid profile)."""
    profile_rank = _PROFILE_RANKS.get((experience_level or "").strip().lower())
    if profile_rank is None:
        return None
    level = title_level(title)
    if level is None:
        return None
    rank, label = level
    if rank >= profile_rank + margin:
        return Skip("seniority", f"Skipped: {label} role")
    return None


# -- Region ------------------------------------------------------------------

# Country -> regions a candidate based/authorised there is eligible for.
_COUNTRY_REGIONS: dict[str, tuple[str, ...]] = {
    "united states": ("US", "North America", "Americas"),
    "usa": ("US", "North America", "Americas"),
    "us": ("US", "North America", "Americas"),
    "canada": ("Canada", "North America", "Americas"),
    "mexico": ("North America", "Americas", "LATAM"),
    "brazil": ("LATAM", "Americas"),
    "argentina": ("LATAM", "Americas"),
    "colombia": ("LATAM", "Americas"),
    "united kingdom": ("UK", "Europe", "EMEA"),
    "uk": ("UK", "Europe", "EMEA"),
    "ireland": ("EU", "Europe", "EMEA"),
    "germany": ("EU", "Europe", "EMEA"),
    "france": ("EU", "Europe", "EMEA"),
    "spain": ("EU", "Europe", "EMEA"),
    "portugal": ("EU", "Europe", "EMEA"),
    "italy": ("EU", "Europe", "EMEA"),
    "netherlands": ("EU", "Europe", "EMEA"),
    "belgium": ("EU", "Europe", "EMEA"),
    "poland": ("EU", "Europe", "EMEA"),
    "sweden": ("EU", "Europe", "EMEA"),
    "denmark": ("EU", "Europe", "EMEA"),
    "finland": ("EU", "Europe", "EMEA"),
    "austria": ("EU", "Europe", "EMEA"),
    "switzerland": ("Europe", "EMEA"),
    "norway": ("Europe", "EMEA"),
    "nigeria": ("Africa", "EMEA"),
    "ghana": ("Africa", "EMEA"),
    "kenya": ("Africa", "EMEA"),
    "south africa": ("Africa", "EMEA"),
    "egypt": ("Africa", "EMEA"),
    "uae": ("EMEA",),
    "india": ("India", "Asia", "APAC"),
    "singapore": ("Asia", "APAC"),
    "japan": ("Asia", "APAC"),
    "philippines": ("Asia", "APAC"),
    "australia": ("Australia", "APAC"),
    "new zealand": ("APAC",),
}
# A broader region implies these narrower ones are covered.
_IMPLIES: dict[str, tuple[str, ...]] = {
    "EU": ("Europe", "EMEA"),
    "Europe": ("EMEA",),
    "Africa": ("EMEA",),
    "US": ("North America", "Americas"),
    "Canada": ("North America", "Americas"),
    "North America": ("Americas",),
    "LATAM": ("Americas",),
    "India": ("Asia", "APAC"),
    "Asia": ("APAC",),
    "Australia": ("APAC",),
}


def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def eligible_regions(profile: dict) -> set[str]:
    """Regions the candidate may work in, from ``search.country`` and
    ``search.work_authorization`` (countries or regions). Empty = unknown."""
    search = profile.get("search", {}) or {}
    entries = _as_list(search.get("country")) + _as_list(
        search.get("work_authorization")
    )
    out: set[str] = set()
    for entry in entries:
        key = entry.strip().lower()
        if not key:
            continue
        regions = set(_COUNTRY_REGIONS.get(key, ())) | set(detect_regions(key))
        out |= regions
    for region in list(out):
        out |= set(_IMPLIES.get(region, ()))
    return out


def check_region(
    regions: list[str] | str, profile: dict, location: str = ""
) -> Skip | None:
    """Skip jobs restricted to regions the candidate is not eligible for."""
    if isinstance(regions, str):
        regions = [r.strip() for r in regions.split(",") if r.strip()]
    if not regions:
        return None
    eligible = eligible_regions(profile)
    if not eligible:
        return None  # unknown candidate country: never guess
    if eligible & set(regions):
        return None
    where = " / ".join(regions)
    return Skip("region", f"Skipped: {where}-only role (not eligible)")


# -- Foreign location --------------------------------------------------------


def home_countries(profile: dict) -> list[str]:
    """Canonical countries the candidate may work in: ``search.country``,
    country entries of ``search.work_authorization`` and the opt-in
    ``search.relocation_countries``. Empty = unknown (rule is a no-op)."""
    search = (profile or {}).get("search", {}) or {}
    own = [canonical_country(e) for e in _as_list(search.get("country"))]
    if not any(own):
        return []  # unknown/unrecognised home country: never guess
    out: list[str] = []
    for key in ("country", "work_authorization", "relocation_countries"):
        for entry in _as_list(search.get(key)):
            c = canonical_country(entry)
            if c and c not in out:
                out.append(c)
    return out


def check_foreign_location(location: str, remote: bool, profile: dict) -> Skip | None:
    """Skip on-site jobs (and remote ones tied to a place) in another country.

    Conservative: unknown/ambiguous locations, worldwide wording, any part
    that could be a home country, and region-restricted remote roles (left to
    ``check_region``) are all kept. Hybrid counts as on-site.
    """
    search = (profile or {}).get("search", {}) or {}
    if search.get("relocation_ok"):
        return None
    home = home_countries(profile)
    if not home or not (location or "").strip():
        return None
    if _WORLDWIDE_RE.search(location.lower()):
        return None
    remote_word = mentions_remote(location)
    is_remote = (remote or remote_word) and not _HYBRID_RE.search(location)
    if is_remote:
        # Only a remote role explicitly tied to a place in its location text;
        # "Remote - US" style region phrasing is check_region's job.
        if not remote_word or detect_regions(location):
            return None
    parts = resolve_location(location)
    if not parts:
        return None
    if any(set(cands) & set(home) for cands in parts):
        return None
    country = next((c[0] for c in parts if len(c) == 1), parts[0][0])
    own = home[0]
    if is_remote:
        reason = f"Remote role tied to {country} (profile country: {own})"
    else:
        reason = f"On-site in {country} (profile country: {own})"
    return Skip("location", reason, country)


def prefilter_posting(posting, profile: dict, cfg: DiscoveryConfig) -> Skip | None:
    """Seniority then region checks for one posting (None = keep)."""
    search = (profile.get("search") or {}) if profile else {}
    if cfg.seniority_filter:
        skip = check_seniority(
            posting.title, search.get("experience_level", ""), cfg.seniority_margin
        )
        if skip:
            return skip
    if cfg.region_filter:
        regions = getattr(posting, "region", "") or detect_regions(
            getattr(posting, "location", "")
        )
        skip = check_region(regions, profile or {})
        if skip:
            return skip
    if getattr(cfg, "foreign_location_filter", True):
        skip = check_foreign_location(
            getattr(posting, "location", "") or "",
            bool(getattr(posting, "remote", False)),
            profile or {},
        )
        if skip:
            return skip
    return None
