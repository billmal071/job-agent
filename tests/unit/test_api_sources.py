"""Tests for keyless API job sources (mocked httpx, no network)."""

from __future__ import annotations

import httpx
import pytest

from job_agent.db.models import Platform
from job_agent.orchestrator.pipeline import _login_driver, get_platform_driver
from job_agent.platforms.api.aggregators import (
    ArbeitnowSource,
    RemoteOKSource,
    RemotiveSource,
    WeWorkRemotelySource,
)
from job_agent.platforms.api.base import API_PLATFORMS, USER_AGENT, is_api_platform
from job_agent.platforms.api.boards import AshbySource, GreenhouseSource, LeverSource

GREENHOUSE = {
    "jobs": [
        {
            "id": 1,
            "title": "Python Backend Engineer",
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
            "location": {"name": "Remote - US"},
            "content": "&lt;p&gt;Build &lt;b&gt;APIs&lt;/b&gt;&lt;/p&gt;",
            "company_name": "Acme",
        },
        {
            "id": 2,
            "title": "Sales Lead",
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
            "location": {"name": "London"},
            "content": "Sell things",
        },
    ]
}
LEVER = [
    {
        "id": "abc",
        "text": "Python Engineer",
        "hostedUrl": "https://jobs.lever.co/acme/abc",
        "applyUrl": "https://jobs.lever.co/acme/abc/apply",
        "categories": {"location": "Berlin"},
        "descriptionPlain": "Write Python",
        "workplaceType": "remote",
    }
]
ASHBY = {
    "jobs": [
        {
            "id": "u1",
            "title": " Data Engineer ",
            "location": "New York",
            "isRemote": False,
            "isListed": True,
            "descriptionPlain": "Pipelines",
            "jobUrl": "https://jobs.ashbyhq.com/acme/u1",
            "applyUrl": "https://jobs.ashbyhq.com/acme/u1/application",
            "compensation": {"compensationTierSummary": "$100K - $150K"},
        },
        {"id": "u2", "title": "Hidden", "isListed": False, "jobUrl": "x"},
    ]
}
REMOTIVE = {
    "jobs": [
        {
            "id": 77,
            "url": "https://remotive.com/remote-jobs/software-dev/x-77",
            "title": "Senior Python Developer",
            "company_name": "Foo",
            "category": "Software Development",
            "tags": ["python"],
            "candidate_required_location": "Worldwide",
            "salary": "$90k",
            "description": "<p>Hello</p>",
        }
    ]
}
ARBEITNOW = {
    "data": [
        {
            "slug": "dev-berlin-1",
            "company_name": "Bar",
            "title": "Python Developer",
            "description": "<p>Berlin job</p>",
            "remote": False,
            "url": "https://www.arbeitnow.com/jobs/companies/bar/dev-berlin-1",
            "tags": ["Software"],
            "location": "Berlin",
        },
        {
            "slug": "dev-remote-2",
            "company_name": "Baz",
            "title": "Python Developer",
            "description": "remote",
            "remote": True,
            "url": "https://www.arbeitnow.com/jobs/companies/baz/dev-remote-2",
            "tags": [],
            "location": "Germany",
        },
    ]
}
REMOTEOK = [
    {"legal": "Please link back to Remote OK", "last_updated": 1},
    {
        "id": "555",
        "position": "Python Engineer",
        "company": "Qux",
        "tags": ["python", "backend"],
        "description": "<p>desc</p>",
        "location": "",
        "salary_min": 80000,
        "salary_max": 120000,
        "url": "https://remoteok.com/remote-jobs/555",
        "apply_url": "https://remoteok.com/l/555",
    },
]
WWR_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Acme Corp: Python Developer</title>
  <region>Anywhere in the World</region>
  <link>https://weworkremotely.com/remote-jobs/acme-python-developer</link>
  <guid>https://weworkremotely.com/remote-jobs/acme-python-developer</guid>
  <description>&lt;p&gt;Remote python role&lt;/p&gt;</description>
</item>
</channel></rss>"""


def _client(routes: dict[str, httpx.Response], calls: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        for key, resp in routes.items():
            if key in str(request.url):
                return resp
        return httpx.Response(404)

    return httpx.Client(
        transport=httpx.MockTransport(handler), headers={"User-Agent": USER_AGENT}
    )


def _json(data, status=200):
    return httpx.Response(status, json=data)


@pytest.fixture
def cfg(settings):
    for name in API_PLATFORMS:
        getattr(settings.platforms, name).max_requests_per_minute = 6000
    settings.platforms.greenhouse.companies = ["acme"]
    settings.platforms.lever.companies = ["acme"]
    settings.platforms.ashby.companies = ["acme"]
    return settings


def test_platform_enum_and_config_cover_all_sources(settings):
    for name in API_PLATFORMS:
        assert Platform(name)
        assert getattr(settings.platforms, name).enabled is False
        assert is_api_platform(name)
    assert not is_api_platform("linkedin")


def test_greenhouse(cfg):
    d = GreenhouseSource(
        cfg, client=_client({"boards-api.greenhouse.io": _json(GREENHOUSE)})
    )
    jobs = d.search_jobs("python")
    assert len(jobs) == 1
    j = jobs[0]
    assert j.external_id == "acme:1"
    assert j.company == "Acme"
    assert j.remote is True
    assert (
        "Build APIs" in j.description and "<" not in j.description.split("Source:")[0]
    )
    assert j.url in j.description  # attribution link
    assert d.get_job_details(j.url) is j


def test_lever(cfg):
    d = LeverSource(cfg, client=_client({"api.lever.co": _json(LEVER)}))
    (j,) = d.search_jobs("python")
    assert j.title == "Python Engineer"
    assert j.remote is True
    assert j.extra["apply_url"].endswith("/apply")


def test_ashby_skips_unlisted_and_strips(cfg):
    d = AshbySource(cfg, client=_client({"api.ashbyhq.com": _json(ASHBY)}))
    jobs = d.search_jobs("data")
    assert [j.title for j in jobs] == ["Data Engineer"]
    assert jobs[0].salary == "$100K - $150K"
    assert jobs[0].remote is False


def test_remotive(cfg):
    calls = []
    d = RemotiveSource(
        cfg, client=_client({"remotive.com/api": _json(REMOTIVE)}, calls)
    )
    (j,) = d.search_jobs("python")
    assert j.remote and j.salary == "$90k"
    assert calls[0].url.params["search"] == "python"


def test_arbeitnow_location_and_remote_filters(cfg):
    d = ArbeitnowSource(cfg, client=_client({"arbeitnow.com/api": _json(ARBEITNOW)}))
    assert len(d.search_jobs("python")) == 2
    # remote jobs always pass a location filter; non-remote must match it
    assert len(d.search_jobs("python", location="Berlin")) == 2
    assert [j.external_id for j in d.search_jobs("python", location="Paris")] == [
        "dev-remote-2"
    ]
    assert [j.external_id for j in d.search_jobs("python", remote=True)] == [
        "dev-remote-2"
    ]


def test_remoteok_skips_metadata(cfg):
    d = RemoteOKSource(cfg, client=_client({"remoteok.com/api": _json(REMOTEOK)}))
    (j,) = d.search_jobs("backend")  # matches on tags
    assert j.external_id == "555"
    assert j.salary == "$80000-$120000"
    assert "Source: Remote OK" in j.description


def test_weworkremotely_rss(cfg):
    calls = []
    d = WeWorkRemotelySource(
        cfg,
        client=_client(
            {"weworkremotely.com/categories": httpx.Response(200, text=WWR_RSS)}, calls
        ),
    )
    (j,) = d.search_jobs("python")
    assert j.company == "Acme Corp"
    assert j.title == "Python Developer"
    assert j.remote is True
    assert "remote-programming-jobs.rss" in str(calls[0].url)


def test_fetches_once_per_run_across_keywords(cfg):
    calls = []
    d = GreenhouseSource(
        cfg, client=_client({"boards-api.greenhouse.io": _json(GREENHOUSE)}, calls)
    )
    d.search_jobs("python")
    d.search_jobs("sales")
    assert len(calls) == 1


def test_http_error_is_swallowed_per_board_and_limit_respected(cfg):
    cfg.platforms.greenhouse.companies = ["bad", "acme"]
    routes = {
        "boards/bad/": httpx.Response(404),
        "boards/acme/": _json(GREENHOUSE),
    }
    d = GreenhouseSource(cfg, client=_client(routes))
    assert len(d.search_jobs("", limit=1)) == 1


def test_user_agent_is_generic():
    assert "@" not in USER_AGENT and "williams" not in USER_AGENT.lower()


def test_apply_returns_false_and_login_noop(cfg):
    d = LeverSource(cfg, client=_client({}))
    d.login()
    job = d.search_jobs("x") or None
    assert job is None
    from job_agent.platforms.base import JobPosting

    jp = JobPosting("1", Platform.LEVER, "t", "c", url="https://jobs.lever.co/a/b")
    assert d.apply(jp, "resume.pdf") is False
    assert d.is_already_applied(jp) is False


def test_pipeline_factory_and_login_skip_credentials(cfg):
    for name in API_PLATFORMS:
        d = get_platform_driver(name, cfg, None)
        assert d.platform.value == name
        d.close()
    d = get_platform_driver("remotive", cfg, None)

    class NoSession:
        def __getattr__(self, _):
            raise AssertionError("credential lookup must be skipped")

    assert _login_driver(d, "remotive", NoSession(), None, {}) is True
