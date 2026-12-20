"""Text helpers for job postings: title/location normalisation, dedupe keys,
remote classification and region detection.

All functions are pure and conservative: when a posting is ambiguous they
prefer "not restricted" / "not duplicate" so a real job is never dropped.
"""

from __future__ import annotations

import re
import unicodedata

# -- Titles / dedupe ---------------------------------------------------------

# Gender tags such as (m/w/d), [f/m/x], m/f/d, (all genders), (gn).
_GENDER_SLASH_RE = re.compile(
    r"[\(\[\{]?\s*\b[mfwdx](?:\s*/\s*[mfwdx\*]){1,3}\*?\s*[\)\]\}]?(?![a-z0-9])",
    re.IGNORECASE,
)
_GENDER_WORD_RE = re.compile(
    r"[\(\[]\s*(?:all\s+genders?|gender[\s-]?neutral|gn)\s*[\)\]]",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[^a-z0-9+#]+")
_REMOTE_WORDS_RE = re.compile(
    r"^(?:remote|fully remote|worldwide|anywhere|global|work from home|wfh)$"
)


def _ascii_fold(text: str) -> str:
    return (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )


def normalize_title(title: str) -> str:
    """Lowercase title without gender tags, punctuation or extra whitespace."""
    t = _ascii_fold(title)
    t = _GENDER_WORD_RE.sub(" ", t)
    t = _GENDER_SLASH_RE.sub(" ", t)
    t = t.lower().replace("&", " and ")
    return _PUNCT_RE.sub(" ", t).strip()


def normalize_location(location: str) -> str:
    loc = _PUNCT_RE.sub(" ", _ascii_fold(location).lower()).strip()
    if not loc or _REMOTE_WORDS_RE.match(loc):
        return "remote"
    return loc


def normalize_company(company: str) -> str:
    return _PUNCT_RE.sub(" ", _ascii_fold(company).lower()).strip()


def dedupe_key(title: str, company: str, location: str = "") -> str:
    """Key shared by near-duplicate postings (company + title + location)."""
    return "|".join(
        (
            normalize_company(company),
            normalize_title(title),
            normalize_location(location),
        )
    )[:600]


# -- Regions -----------------------------------------------------------------

# Canonical region -> pattern matched against a (lowercased) location string.
_REGION_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(pat, re.IGNORECASE)
    for name, pat in {
        "US": r"(?<![a-z])(?:usa|u\.s\.a?\.?|us|united states(?: of america)?)(?![a-z])",
        "Canada": r"\bcanada\b",
        "UK": r"(?<![a-z])(?:uk|u\.k\.|united kingdom|great britain)(?![a-z])",
        "EU": r"(?<![a-z])(?:eu|european union)(?![a-z])",
        "Europe": r"\beurope(?:an)?\b",
        "EMEA": r"\bemea\b",
        "Asia": r"\basia\b",
        "APAC": r"\bapac\b|\basia[\s-]?pacific\b",
        "LATAM": r"\blatam\b|\blatin america\b",
        "North America": r"\bnorth america\b",
        "Americas": r"\bamericas\b",
        "Africa": (
            r"\bafrica\b|\b(?:egypt|nigeria|ghana|kenya|south africa|morocco"
            r"|tunisia|ethiopia|uganda|tanzania|rwanda|senegal)\b"
        ),
        "Australia": r"\baustralia\b",
        "India": r"\bindia\b",
    }.items()
}
_EXCLUSION_RE = re.compile(
    r"\b(?:excluding|except|excl\.?|outside(?: of)?|other than|apart from|not in(?!-(?:office|person|site|house|store|branch)))\b"
)
# A closed parenthesised clause (one nesting level). The alternatives are
# disjoint, so matching is linear; the keyword is looked for inside the clause
# afterwards instead of inside the regex, where an unclosed "(" followed by
# many keywords retried the whole suffix at every keyword (quadratic).
_NESTED_RE = re.compile(r"\([^()]*\)")
_PAREN_CLAUSE_RE = re.compile(r"\(((?:[^()]|\([^()]*\))*)\)")
_WORLDWIDE_RE = re.compile(r"\b(?:worldwide|anywhere|global(?:ly)?|world[\s-]?wide)\b")


def strip_exclusions(low: str) -> str:
    """Drop exclusion clauses from lowercased location text.

    A closed parenthesised clause is removed alone, keeping the affirmative
    text around it: "US (except Alaska), Canada" -> "us (), canada". An
    open-ended exclusion has an uncertain boundary, so everything from it on
    is dropped: "excluding Nigeria" -> "".
    """

    def _clause(m: re.Match[str]) -> str:
        content = m.group(1)
        # Only a keyword outside nested parentheses makes this clause the
        # exclusion; otherwise the nested clauses are judged on their own.
        masked = _NESTED_RE.sub(lambda n: "\0" * len(n.group(0)), content)
        kw = _EXCLUSION_RE.search(masked)
        if kw is None:
            return "(" + _PAREN_CLAUSE_RE.sub(_clause, content) + ")"
        # Keep only the text before the keyword, minus trailing separators,
        # with any exclusion clauses nested in that retained prefix cleaned
        # too (else a later search would cut the text at the inner keyword).
        prefix = content[: kw.start()].rstrip(",; \t\n\r\f\v")
        return "(" + _PAREN_CLAUSE_RE.sub(_clause, prefix) + ")"

    low = _PAREN_CLAUSE_RE.sub(_clause, low)
    excl = _EXCLUSION_RE.search(low)
    return low[: excl.start()] if excl else low


def regions_in_text(text: str) -> list[str]:
    """Regions named anywhere in text, exclusions ignored (naive match)."""
    low = (text or "").lower()
    return [name for name, rx in _REGION_PATTERNS.items() if rx.search(low)]


def detect_regions(text: str) -> list[str]:
    """Canonical regions a location string restricts the role to ([] = none).

    "Remote - US or Canada" -> ["US", "Canada"]; "Worldwide" -> [].
    Ambiguous mixes such as "Worldwide (excluding US)" return [] so the job
    is never dropped on a guess.
    """
    low = strip_exclusions((text or "").lower())
    if not low.strip():
        return []
    found = [name for name, rx in _REGION_PATTERNS.items() if rx.search(low)]
    if found and _WORLDWIDE_RE.search(low):
        return []
    return found


# -- Remote ------------------------------------------------------------------

_REMOTE_RE = re.compile(r"\bremote\b(?!\s+(?:sensing|control|access))", re.IGNORECASE)
_NOT_REMOTE_RE = re.compile(
    r"\b(?:not|non|no|never|isn'?t|aren'?t|without)[\s\-]+(?:fully\s+|100%\s+)?remote\b",
    re.IGNORECASE,
)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.IGNORECASE)


def mentions_remote(*texts: str) -> bool:
    """True if any text says "remote" (explicit negations such as "not remote" excepted)."""
    return any(
        _REMOTE_RE.search(cleaned)
        for t in texts
        if (cleaned := _NOT_REMOTE_RE.sub("", t or ""))
    )


_AFRICA_CONTINENT_RE = re.compile(r"\bafrica\b")
_SOUTH_AFRICA_RE = re.compile(r"\bsouth\s+africa\b")


def _has_region_signal(low: str) -> bool:
    """True if lowercased text names a region (not just a concrete African country)."""
    for name, rx in _REGION_PATTERNS.items():
        if name == "Africa":
            if _AFRICA_CONTINENT_RE.search(_SOUTH_AFRICA_RE.sub(" ", low)):
                return True
        elif rx.search(low):
            return True
    return False


def classify_remote(
    location: str,
    title: str = "",
    *,
    workplace_type: str | None = None,
    structured_remote: bool | None = None,
    remote_board: bool = False,
) -> tuple[bool, list[str]]:
    """Return ``(remote, regions)`` for a posting.

    Structured fields win: ``workplace_type`` (remote/hybrid/onsite) then
    ``structured_remote``. Otherwise "remote" tokens in location/title count.
    ``remote_board`` marks sources that only list remote jobs; there a blank,
    worldwide or region-only location is remote, but a concrete city or
    country (e.g. "Munich") is not blanket-labelled remote.
    ``regions`` holds any region restriction found in the location (e.g.
    "Asia Only"); such jobs are remote-but-region-restricted.
    """
    regions = detect_regions(location)
    wt = (workplace_type or "").strip().lower().replace("-", "").replace(" ", "")
    if wt and wt != "unspecified":
        return wt == "remote", regions
    if structured_remote is not None:
        return bool(structured_remote) or mentions_remote(location), regions
    if mentions_remote(location, title):
        return not _HYBRID_RE.search(location or ""), regions
    if remote_board:
        loc = (location or "").strip().lower()
        if not loc or normalize_location(loc) == "remote" or _WORLDWIDE_RE.search(loc):
            return True, regions
        # Region-only text counts as remote even with exclusions ("US (except
        # Alaska)"), but a concrete country ("Luxor, Egypt") does not.
        cleaned = strip_exclusions(loc)
        # An exclusion-only condition ("Outside US") describes eligibility,
        # not a concrete place, so it still reads as region-only remote.
        return (
            _has_region_signal(cleaned)
            or (not re.sub(r"[()\s,;]+", "", cleaned) and bool(regions_in_text(loc)))
        ), regions
    return False, regions
