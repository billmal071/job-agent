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
        "UK": (
            r"(?<![a-z])(?:uk|u\.k\.|united kingdom|great britain"
            r"|northern ireland)(?![a-z])"
        ),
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
# Countries a *remote* role is often limited to ("Remote, Poland"). Only
# read together with "remote": an on-site "Berlin, Germany" is a place, not a
# remote-eligibility restriction. Names that are also US states or common
# words (Georgia, Jersey, Chad...) are left out on purpose.
_REMOTE_COUNTRY_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(rf"\b(?:{pat})\b", re.IGNORECASE)
    for name, pat in {
        "Germany": "germany|deutschland",
        "France": "france",
        "Spain": "spain",
        "Portugal": "portugal",
        "Italy": "italy",
        "Netherlands": "netherlands|the netherlands",
        "Belgium": "belgium",
        "Poland": "poland",
        "Ireland": "(?<!northern )ireland",
        "Sweden": "sweden",
        "Denmark": "denmark",
        "Finland": "finland",
        "Norway": "norway",
        "Austria": "austria",
        "Switzerland": "switzerland",
        "Czechia": "czechia|czech republic",
        "Romania": "romania",
        "Greece": "greece",
        "Israel": "israel",
        "Turkey": "turkey|türkiye",
        "Mexico": "(?<!new )mexico",
        "Brazil": "brazil",
        "Argentina": "argentina",
        "Colombia": "colombia",
        "Chile": "chile",
        "Japan": "japan",
        "Singapore": "singapore",
        "Philippines": "philippines",
        "New Zealand": "new zealand",
    }.items()
}
# EU members above: an EU work authorisation covers them.
EU_COUNTRIES = (
    "Germany",
    "France",
    "Spain",
    "Portugal",
    "Italy",
    "Netherlands",
    "Belgium",
    "Poland",
    "Ireland",
    "Sweden",
    "Denmark",
    "Finland",
    "Austria",
    "Czechia",
    "Romania",
    "Greece",
)
_EXCLUSION_RE = re.compile(
    r"\b(?:excluding|except|excl\.?|outside(?: of)?|other than|apart from|not in(?![-\s]+(?:office|person|site|house|store|branch)\b))\b"
)
_WORLDWIDE_RE = re.compile(r"\b(?:worldwide|anywhere|global(?:ly)?|world[\s-]?wide)\b")
_OPEN_TO_CLOSE = {"(": ")", "[": "]"}
_CLOSERS = frozenset(_OPEN_TO_CLOSE.values())
_SEPARATORS = ",; \t\n\r\f\v"


# A cleaned group is a list of items (str or nested list); flattened once at
# the end so deep nesting never re-copies the same text at every level.
_Node = list


def _own_pieces(parts):
    """Yield (is_child, str | node) for a frame, expanding unmatched openers.

    An unmatched opener is kept as ``(None, (opener, its_parts))`` instead of
    being copied into its parent, so malformed nesting stays linear; its text
    counts as the parent's own text.
    """
    todo = [iter(parts)]
    while todo:
        for kind, item in todo[-1]:
            if kind is None:
                opener, inner = item
                yield False, opener
                todo.append(iter(inner))
                break
            yield kind, item
        else:
            todo.pop()


def _clean_group(open_ch: str, parts: list[tuple[bool, object]]) -> _Node:
    """Clean one closed bracket group; ``parts`` are (is_child, str | node).

    Children are already cleaned. Only a keyword in the group's own text (not
    inside a child) makes the group an exclusion; then just the text before it
    is kept, children included.
    """
    parts = list(_own_pieces(parts))
    masked = "".join("\0" if child else text for child, text in parts)  # type: ignore[misc]
    kw = _EXCLUSION_RE.search(masked)
    items: list[object] = [open_ch]
    if kw is None:
        items.extend(item for _, item in parts)
    else:
        kept: list[object] = []
        pos = 0  # position in ``masked``
        for child, item in parts:
            width = 1 if child else len(item)  # type: ignore[arg-type]
            if pos + width > kw.start():
                if not child:
                    kept.append(item[: kw.start() - pos])  # type: ignore[index]
                break
            kept.append(item)
            pos += width
        if kept and isinstance(kept[-1], str):
            kept[-1] = kept[-1].rstrip(_SEPARATORS)
        items.extend(kept)
    items.append(_OPEN_TO_CLOSE[open_ch])
    return items


def _flatten(root: list[object]) -> str:
    out: list[str] = []
    todo: list[object] = [iter(root)]
    while todo:
        for item in todo[-1]:  # type: ignore[union-attr]
            if isinstance(item, str):
                out.append(item)
            else:
                todo.append(iter(item))  # type: ignore[arg-type]
                break
        else:
            todo.pop()
    return "".join(out)


def strip_exclusions(low: str) -> str:
    """Drop exclusion clauses from lowercased location text.

    A closed bracketed clause ("(...)" or "[...]", at any nesting depth) is
    cut at its exclusion keyword alone, keeping the affirmative text around
    it: "US (except Alaska), Canada" -> "us (), canada". An open-ended
    exclusion has an uncertain boundary, so everything from it on is dropped:
    "excluding Nigeria" -> "". One linear pass with a stack.
    """
    # Each frame: (open char or "", pieces); piece = (is_child, str | node).
    stack: list[tuple[str, list[tuple[bool, object]]]] = [("", [])]
    buf: list[str] = []

    def flush() -> None:
        if buf:
            stack[-1][1].append((False, "".join(buf)))
            buf.clear()

    for ch in low:
        if ch in _OPEN_TO_CLOSE:
            flush()
            stack.append((ch, []))
        elif ch in _CLOSERS and len(stack) > 1 and _OPEN_TO_CLOSE[stack[-1][0]] == ch:
            flush()
            open_ch, parts = stack.pop()
            stack[-1][1].append((True, _clean_group(open_ch, parts)))
        else:
            buf.append(ch)
    flush()
    # Unclosed openers stay literal text of their parent.
    while len(stack) > 1:
        open_ch, parts = stack.pop()
        stack[-1][1].append((None, (open_ch, parts)))  # type: ignore[arg-type]
    low = _flatten([item for _, item in _own_pieces(stack[0][1])])
    excl = _EXCLUSION_RE.search(low)
    return low[: excl.start()] if excl else low


def regions_in_text(text: str) -> list[str]:
    """Regions named anywhere in text, exclusions ignored (naive match)."""
    low = (text or "").lower()
    return [name for name, rx in _REGION_PATTERNS.items() if rx.search(low)]


def detect_regions(text: str) -> list[str]:
    """Canonical regions a location string restricts the role to ([] = none).

    "Remote - US or Canada" -> ["US", "Canada"]; "Remote, Poland" ->
    ["Poland"] (countries count only next to "remote"); "Worldwide" -> [].
    Ambiguous mixes such as "Worldwide (excluding US)" return [] so the job
    is never dropped on a guess.
    """
    # One space between words, so "New\nMexico" is still New Mexico.
    low = strip_exclusions(" ".join((text or "").lower().split()))
    if not low.strip():
        return []
    found = [name for name, rx in _REGION_PATTERNS.items() if rx.search(low)]
    if mentions_remote(low):
        found += [
            name
            for name, rx in _REMOTE_COUNTRY_PATTERNS.items()
            if name not in found and rx.search(low)
        ]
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
            or (
                not re.sub(r"[()\[\]\s,;]+", "", cleaned) and bool(regions_in_text(loc))
            )
        ), regions
    return False, regions


# A pay range written in a posting body, e.g. "$150,000 - $200,000 USD",
# "£60k–£75k", "€70.000 to €90.000" or "$45 - $60 per hour". Both ends are
# required: a lone amount is too often a funding figure or a bonus.
_AMOUNT = r"(?:\d{1,3}(?:[,.]\d{3})+|\d+(?:\.\d+)?)\s*[kK]?"
_SALARY_RE = re.compile(
    rf"(?P<cur>[$£€])\s?(?P<lo>{_AMOUNT})"
    rf"\s*(?:-|–|—|to|and)\s*"
    rf"(?:(?P=cur)\s?)?(?P<hi>{_AMOUNT})"
    r"(?:\s*(?P<code>USD|CAD|AUD|EUR|GBP|SGD|NZD)\b)?"
    r"(?:\s*(?P<per>(?:/\s*|per\s+)(?:hour|hr|year|yr|annum)))?",
    re.IGNORECASE,
)


def _amount_value(raw: str) -> float:
    raw = raw.strip()
    mult = 1000 if raw[-1:] in "kK" else 1
    digits = raw.rstrip("kK").strip()
    if re.fullmatch(r"\d{1,3}(?:[,.]\d{3})+", digits):
        digits = re.sub(r"[,.]", "", digits)
    try:
        return float(digits) * mult
    except ValueError:
        return 0.0


def extract_salary(text: str | None) -> str | None:
    """First pay range stated in ``text`` (as written), or None.

    Annual ranges need both ends of at least 1,000; hourly ranges must say so
    ("/hr", "per hour"). The low end may not exceed the high end.
    """
    if not text:
        return None
    for m in _SALARY_RE.finditer(text):
        lo, hi = _amount_value(m.group("lo")), _amount_value(m.group("hi"))
        if not lo or not hi or lo > hi:
            continue
        hourly = bool(m.group("per")) and m.group("per").lower().rstrip("s").endswith(
            ("hour", "hr")
        )
        if hourly:
            if hi > 1000:
                continue
        elif lo < 1000:
            continue
        return " ".join(m.group(0).split())[:100]
    return None
