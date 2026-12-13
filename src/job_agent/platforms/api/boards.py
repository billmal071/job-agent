"""Company-board APIs: Greenhouse, Lever, Ashby (user-configured slugs)."""

from __future__ import annotations

import re

from job_agent.db.models import Platform
from job_agent.platforms.api.base import ApiJobSource, html_to_text
from job_agent.platforms.base import JobPosting
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class _BoardSource(ApiJobSource):
    """Fetches each configured company slug once per run."""

    def fetch(
        self, query: str, location: str, remote: bool, limit: int
    ) -> list[JobPosting]:
        out: list[JobPosting] = []
        attempted = failed = 0
        for slug in (s.strip() for s in self.config.companies):
            if not slug:
                continue
            attempted += 1
            try:
                resp = self._get_cached(self.board_url(slug))
                out.extend(self.parse(slug, resp.json()))
            except Exception as e:
                failed += 1
                log.warning(
                    "board_fetch_failed",
                    platform=self.platform.value,
                    slug=slug,
                    error=str(e),
                )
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


_REMOTE_RE = re.compile(r"\bremote\b(?!\s+(?:sensing|control|access))", re.IGNORECASE)


_NOT_REMOTE_RE = re.compile(
    r"\b(?:not|non|no|never|isn'?t|aren'?t|without)[\s\-]+(?:fully\s+|100%\s+)?remote\b",
    re.IGNORECASE,
)


def _is_remote(*texts: str) -> bool:
    # Check explicit negations ("On-site (not remote)") before the positive match.
    return any(
        _REMOTE_RE.search(cleaned)
        for t in texts
        if (cleaned := _NOT_REMOTE_RE.sub("", t or ""))
    )


def _ashby_remote(j: dict, loc: str) -> bool:
    """workplaceType wins over isRemote (hybrid roles set isRemote too)."""
    wt = str(j.get("workplaceType") or "").lower()
    if wt:
        return wt == "remote"
    return bool(j.get("isRemote")) or _is_remote(loc)


def _lever_remote(j: dict, loc: str) -> bool:
    """Explicit workplaceType wins; fall back to the location heuristic."""
    wt = str(j.get("workplaceType") or "").lower()
    if wt and wt != "unspecified":
        return wt == "remote"
    return _is_remote(loc)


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
                    company=slug,
                    location=loc,
                    description=self._attribute(self._description(j), url),
                    url=url,
                    salary=salary,
                    remote=_lever_remote(j, loc),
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
                    company=slug,
                    location=loc,
                    description=self._attribute(
                        j.get("descriptionPlain")
                        or html_to_text(j.get("descriptionHtml")),
                        url,
                    ),
                    url=url,
                    salary=comp or None,
                    remote=_ashby_remote(j, loc),
                    extra={
                        "slug": slug,
                        "source": self.source_name,
                        "apply_url": j.get("applyUrl", ""),
                    },
                )
            )
        return out
