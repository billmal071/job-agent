"""Remote-job aggregator feeds: Remotive, Arbeitnow, RemoteOK, We Work Remotely."""

from __future__ import annotations

from defusedxml import ElementTree as ET

from job_agent.db.models import Platform
from job_agent.platforms.api.base import ApiJobSource, html_to_text, parse_posted
from job_agent.platforms.base import JobPosting
from job_agent.utils.job_text import classify_remote
from job_agent.utils.logging import get_logger

log = get_logger(__name__)


class RemotiveSource(ApiJobSource):
    platform = Platform.REMOTIVE
    source_name = "Remotive"
    API = "https://remotive.com/api/remote-jobs"

    def fetch(self, query, location, remote, limit):
        # One general feed per run; keywords/location are filtered locally.
        return self._feed(lambda: self.parse(self._get_cached(self.API).json()))

    def parse(self, data) -> list[JobPosting]:
        out = []
        for j in (data or {}).get("jobs", []):
            url = j.get("url", "")
            loc = j.get("candidate_required_location", "") or ""
            remote, regions = classify_remote(
                loc, j.get("title", ""), remote_board=True
            )
            out.append(
                JobPosting(
                    external_id=str(j["id"]),
                    platform=self.platform,
                    title=j.get("title", ""),
                    company=j.get("company_name", ""),
                    location=loc,
                    description=self._attribute(
                        html_to_text(j.get("description")), url
                    ),
                    url=url,
                    salary=j.get("salary") or None,
                    remote=remote,
                    region=", ".join(regions),
                    posted_at=parse_posted(j.get("publication_date")),
                    extra={
                        "tags": j.get("tags", []) + [j.get("category", "")],
                        "source": self.source_name,
                    },
                )
            )
        return out


class ArbeitnowSource(ApiJobSource):
    platform = Platform.ARBEITNOW
    source_name = "Arbeitnow"
    API = "https://www.arbeitnow.com/api/job-board-api"

    # Pages are 300 postings (newest first); a few pages cover the fresh feed.
    MAX_PAGES = 5

    def fetch(self, query, location, remote, limit):
        return self._feed(self._fetch_pages)

    def _fetch_pages(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        url: str | None = self.API
        for _ in range(self.MAX_PAGES):
            if not url:
                break
            data = self._get_cached(url).json()
            out.extend(self.parse(data))
            url = ((data or {}).get("links") or {}).get("next")
        return out

    def parse(self, data) -> list[JobPosting]:
        out = []
        for j in (data or {}).get("data", []):
            url = j.get("url", "")
            loc = j.get("location", "") or ""
            # The posting's own flag decides; a city-only location such as
            # "Munich" with remote=false is never labelled remote.
            flag = j.get("remote")
            remote, regions = classify_remote(
                loc,
                j.get("title", ""),
                structured_remote=None if flag is None else bool(flag),
            )
            out.append(
                JobPosting(
                    external_id=j["slug"],
                    platform=self.platform,
                    title=j.get("title", ""),
                    company=j.get("company_name", ""),
                    location=loc,
                    description=self._attribute(
                        html_to_text(j.get("description")), url
                    ),
                    url=url,
                    remote=remote,
                    region=", ".join(regions),
                    posted_at=parse_posted(j.get("created_at")),
                    extra={"tags": j.get("tags", []), "source": self.source_name},
                )
            )
        return out


class RemoteOKSource(ApiJobSource):
    platform = Platform.REMOTEOK
    source_name = "Remote OK"
    API = "https://remoteok.com/api"

    def fetch(self, query, location, remote, limit):
        return self._feed(lambda: self.parse(self._get_cached(self.API).json()))

    def parse(self, data) -> list[JobPosting]:
        out = []
        # First element is legal/metadata, not a job.
        for j in (data or [])[1:]:
            if not isinstance(j, dict) or not j.get("id"):
                continue
            url = j.get("url") or j.get("apply_url") or ""
            salary = None
            if j.get("salary_min") and j.get("salary_max"):
                salary = f"${j['salary_min']}-${j['salary_max']}"
            loc = j.get("location", "") or "Remote"
            remote, regions = classify_remote(
                loc, j.get("position", ""), remote_board=True
            )
            out.append(
                JobPosting(
                    external_id=str(j["id"]),
                    platform=self.platform,
                    title=j.get("position", ""),
                    company=j.get("company", ""),
                    location=loc,
                    description=self._attribute(
                        html_to_text(j.get("description")), url
                    ),
                    url=url,
                    salary=salary,
                    remote=remote,
                    region=", ".join(regions),
                    posted_at=parse_posted(j.get("epoch") or j.get("date")),
                    extra={
                        "tags": j.get("tags", []),
                        "source": self.source_name,
                        "apply_url": j.get("apply_url", ""),
                    },
                )
            )
        return out


class WeWorkRemotelySource(ApiJobSource):
    platform = Platform.WEWORKREMOTELY
    source_name = "We Work Remotely"
    FEED = "https://weworkremotely.com/categories/{category}.rss"

    def fetch(self, query, location, remote, limit):
        return self._feed(self._fetch_categories)

    def _fetch_categories(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        cats = self.config.categories or ["remote-programming-jobs"]
        failures = 0
        for cat in cats:
            try:
                resp = self._get_cached(self.FEED.format(category=cat))
                out.extend(self.parse(resp.text, cat))
            except Exception as e:
                failures += 1
                log.warning("wwr_fetch_failed", category=cat, error=str(e))
        if failures == len(cats):
            raise RuntimeError("weworkremotely: all category feeds failed")
        return out

    def parse(self, xml_text: str, category: str = "") -> list[JobPosting]:
        out = []
        root = ET.fromstring(xml_text)
        for item in root.iter("item"):
            raw_title = (item.findtext("title") or "").strip()
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            url = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or url).strip()
            region = (item.findtext("region") or "").strip()
            remote, regions = classify_remote(
                region or "Remote", title, remote_board=True
            )
            out.append(
                JobPosting(
                    external_id=guid,
                    platform=self.platform,
                    title=title,
                    company=company,
                    location=region or "Remote",
                    description=self._attribute(
                        html_to_text(item.findtext("description")), url
                    ),
                    url=url,
                    remote=remote,
                    region=", ".join(regions),
                    posted_at=parse_posted(item.findtext("pubDate")),
                    extra={
                        "tags": [category] if category else [],
                        "source": self.source_name,
                    },
                )
            )
        return out
