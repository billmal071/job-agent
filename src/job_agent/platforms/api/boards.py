"""Company-board APIs: Greenhouse, Lever, Ashby (user-configured slugs)."""

from __future__ import annotations

from job_agent.db.models import Platform
from job_agent.platforms.api.base import ApiJobSource, html_to_text, parse_posted
from job_agent.platforms.base import JobPosting
from job_agent.utils.job_text import (
    classify_remote,
    detect_regions,
    mentions_remote,
)
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class _BoardSource(ApiJobSource):
    """Fetches each configured company slug once per run."""

    def fetch(
        self, query: str, location: str, remote: bool, limit: int
    ) -> list[JobPosting]:
        return self._feed(self._fetch_boards)

    def _fetch_boards(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        attempted = failed = 0
        for entry in self.config.companies:
            slug, name = split_board_entry(entry)
            if not slug:
                continue
            attempted += 1
            try:
                resp = self._get_cached(self.board_url(slug))
                postings = self.parse(slug, resp.json())
                if name:
                    for p in postings:
                        p.company = name
                out.extend(postings)
            except Exception as e:
                failed += 1
                log.warning(
                    "board_fetch_failed",
                    platform=self.platform.value,
                    slug=slug,
                    error=str(e),
                )
                self.source_warnings.append(_board_failure(self.source_name, slug, e))
        if attempted and failed == attempted:
            # Surface total failure so discovery does not report an empty success.
            raise RuntimeError(
                f"{self.platform.value}: all {attempted} configured boards failed"
            )
        return out

    def board_url(self, slug: str) -> str:
        raise NotImplementedError

    def parse(self, slug: str, data) -> list[JobPosting]:
        raise NotImplementedError


def split_board_entry(entry: str) -> tuple[str, str]:
    """``"openai=OpenAI"`` -> ``("openai", "OpenAI")``; ``"ramp"`` -> ``("ramp", "")``.

    The optional display name is used as the company for that board's jobs
    (Lever and Ashby only expose the slug).
    """
    slug, _, name = str(entry or "").partition("=")
    return slug.strip(), name.strip()


def company_from_slug(slug: str) -> str:
    """Readable company name for a board slug: "acme-corp" -> "Acme Corp"."""
    words = slug.replace("_", " ").replace("-", " ").split()
    return " ".join(w[:1].upper() + w[1:] for w in words) or slug


def _board_failure(source: str, slug: str, exc: Exception) -> str:
    """One line for the run's warnings: which board failed and what to do."""
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if code == 404:
        return (
            f"{source} board '{slug}' was not found (404): check the slug in "
            f"platforms.{source.lower()}.companies"
        )
    reason = (str(exc).splitlines() or [type(exc).__name__])[0][:120]
    return f"{source} board '{slug}' could not be loaded: {reason}"


def _is_remote(*texts: str) -> bool:
    return mentions_remote(*texts)


def _region(loc: str) -> str:
    return ", ".join(detect_regions(loc))


def _ashby_remote(j: dict, loc: str) -> bool:
    """workplaceType wins over isRemote (hybrid roles set isRemote too)."""
    structured = j.get("isRemote")
    return classify_remote(
        loc,
        workplace_type=str(j.get("workplaceType") or ""),
        structured_remote=bool(structured) if structured is not None else None,
    )[0]


def _lever_remote(j: dict, loc: str) -> bool:
    """Explicit workplaceType wins; fall back to the location heuristic."""
    return classify_remote(loc, workplace_type=str(j.get("workplaceType") or ""))[0]


class GreenhouseSource(_BoardSource):
    platform = Platform.GREENHOUSE
    source_name = "Greenhouse"

    def board_url(self, slug: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"

    def parse(self, slug: str, data) -> list[JobPosting]:
        out = []
        for j in (data or {}).get("jobs", []):
            url = j.get("absolute_url", "")
            loc = (j.get("location") or {}).get("name", "")
            out.append(
                JobPosting(
                    external_id=f"{slug}:{j['id']}",
                    platform=self.platform,
                    title=(j.get("title") or "").strip(),
                    company=j.get("company_name") or slug,
                    location=loc,
                    description=self._attribute(html_to_text(j.get("content")), url),
                    url=url,
                    remote=_is_remote(loc, j.get("title", "")),
                    region=_region(loc),
                    # first_published is the original date; updated_at moves
                    # on every edit and would make old postings look new.
                    posted_at=parse_posted(
                        j.get("first_published") or j.get("updated_at")
                    ),
                    extra={"slug": slug, "source": self.source_name},
                )
            )
        return out


class LeverSource(_BoardSource):
    platform = Platform.LEVER
    source_name = "Lever"

    def board_url(self, slug: str) -> str:
        return f"https://api.lever.co/v0/postings/{slug}?mode=json"

    @staticmethod
    def _description(j: dict) -> str:
        """Opening text + requirement lists + closing content."""
        parts = [j.get("descriptionPlain") or html_to_text(j.get("description"))]
        for lst in j.get("lists") or []:
            heading = (lst.get("text") or "").strip()
            body = html_to_text(lst.get("content"))
            if heading or body:
                parts.append(f"{heading}\n{body}".strip())
        parts.append(j.get("additionalPlain") or html_to_text(j.get("additional")))
        return "\n\n".join(p for p in parts if p and p.strip())

    def parse(self, slug: str, data) -> list[JobPosting]:
        out = []
        for j in data or []:
            url = j.get("hostedUrl", "")
            cats = j.get("categories") or {}
            locs = [cats.get("location", "") or ""]
            locs += [x for x in (cats.get("allLocations") or []) if isinstance(x, str)]
            loc = "; ".join(dict.fromkeys(x.strip() for x in locs if x and x.strip()))
            sal = j.get("salaryRange") or {}
            salary = None
            if sal.get("min") and sal.get("max"):
                salary = f"{sal['min']}-{sal['max']} {sal.get('currency', '')}".strip()
            out.append(
                JobPosting(
                    external_id=f"{slug}:{j['id']}",
                    platform=self.platform,
                    title=(j.get("text") or "").strip(),
                    company=company_from_slug(slug),
                    location=loc,
                    description=self._attribute(self._description(j), url),
                    url=url,
                    salary=salary,
                    remote=_lever_remote(j, loc),
                    region=_region(loc),
                    posted_at=parse_posted(j.get("createdAt")),
                    extra={
                        "slug": slug,
                        "source": self.source_name,
                        "apply_url": j.get("applyUrl", ""),
                    },
                )
            )
        return out


class AshbySource(_BoardSource):
    platform = Platform.ASHBY
    source_name = "Ashby"

    def board_url(self, slug: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"

    def parse(self, slug: str, data) -> list[JobPosting]:
        out = []
        for j in (data or {}).get("jobs", []):
            if j.get("isListed") is False:
                continue
            url = j.get("jobUrl", "")
            loc = j.get("location", "") or ""
            comp = (j.get("compensation") or {}).get("compensationTierSummary")
            out.append(
                JobPosting(
                    external_id=f"{slug}:{j['id']}",
                    platform=self.platform,
                    title=(j.get("title") or "").strip(),
                    company=company_from_slug(slug),
                    location=loc,
                    description=self._attribute(
                        j.get("descriptionPlain")
                        or html_to_text(j.get("descriptionHtml")),
                        url,
                    ),
                    url=url,
                    salary=comp or None,
                    remote=_ashby_remote(j, loc),
                    region=_region(loc),
                    posted_at=parse_posted(j.get("publishedAt")),
                    extra={
                        "slug": slug,
                        "source": self.source_name,
                        "apply_url": j.get("applyUrl", ""),
                    },
                )
            )
        return out
