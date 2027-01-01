"""Tests for keyless API job sources (mocked httpx, no network)."""

from __future__ import annotations

from pathlib import Path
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
from job_agent.platforms.api.base import (
    API_PLATFORMS,
    ApiJobSource,
    USER_AGENT,
    is_api_platform,
)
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
    d = AshbySource(
        cfg,
        client=_client(
            {
                "api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true": _json(
                    ASHBY
                )
            }
        ),
    )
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
    assert "search" not in calls[0].url.params  # general feed, filtered locally


def test_arbeitnow_location_and_remote_filters(cfg):
    d = ArbeitnowSource(cfg, client=_client({"arbeitnow.com/api": _json(ARBEITNOW)}))
    assert len(d.search_jobs("python")) == 2
    # remote jobs must still match the location unless worldwide/anywhere
    assert [j.external_id for j in d.search_jobs("python", location="Berlin")] == [
        "dev-berlin-1"
    ]
    assert [j.external_id for j in d.search_jobs("python", location="Germany")] == [
        "dev-remote-2"
    ]
    assert d.search_jobs("python", location="Paris") == []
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
    with pytest.raises(RuntimeError):  # sole board 404s -> total failure surfaced
        d.search_jobs("x")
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


def test_wwr_uses_defusedxml_and_rejects_entity_bombs(cfg):
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "x"><!ENTITY b "&a;&a;">]>'
        "<rss><channel><item><title>&b;</title></item></channel></rss>"
    )
    d = WeWorkRemotelySource(cfg, client=_client({}))
    with pytest.raises(Exception):
        d.parse(bomb)


def test_wwr_raises_when_all_categories_fail(cfg):
    d = WeWorkRemotelySource(cfg, client=_client({}))
    with pytest.raises(RuntimeError):
        d.search_jobs("python")


def test_remote_location_filter_worldwide_passes(cfg):
    d = WeWorkRemotelySource(
        cfg,
        client=_client({"weworkremotely.com": httpx.Response(200, text=WWR_RSS)}),
    )
    assert len(d.search_jobs("python", location="Berlin")) == 1  # Anywhere


def test_arbeitnow_follows_next_links_with_cap(cfg):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        page = int(request.url.params.get("page", "1"))
        job = dict(ARBEITNOW["data"][0], slug=f"j{page}")
        return httpx.Response(
            200,
            json={
                "data": [job],
                "links": {
                    "next": f"https://www.arbeitnow.com/api/job-board-api?page={page + 1}"
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    d = ArbeitnowSource(cfg, client=client)
    jobs = d.search_jobs("python", limit=50)
    assert len(jobs) == ArbeitnowSource.MAX_PAGES
    assert len(calls) == ArbeitnowSource.MAX_PAGES


def test_remote_sensing_title_not_remote(cfg):
    from job_agent.platforms.api.boards import _is_remote

    assert not _is_remote("Berlin", "Remote Sensing Engineer")
    assert _is_remote("Remote - US", "Engineer")


def test_cpp_query_does_not_match_csharp(cfg):
    from job_agent.platforms.base import JobPosting

    m = ApiJobSource._matches
    csharp = JobPosting("1", Platform.LEVER, "C# Developer", "c")
    cpp = JobPosting("2", Platform.LEVER, "C++ Developer", "c")
    assert not m(csharp, "c++", "", False)
    assert m(cpp, "c++", "", False)
    assert not m(cpp, "c#", "", False)


def test_limit_zero_returns_nothing(cfg):
    d = GreenhouseSource(
        cfg, client=_client({"boards-api.greenhouse.io": _json(GREENHOUSE)})
    )
    assert d.search_jobs("", limit=0) == []


def test_api_platforms_skip_login_test_and_settings_credentials(cfg):
    from job_agent.dashboard.app import create_app

    app = create_app(cfg)
    resp = app.test_client().post("/actions/test-login", data={"platform": "remotive"})
    assert b"no login needed" in resp.data


def test_java_query_does_not_match_javascript(cfg):
    from job_agent.platforms.base import JobPosting

    m = ApiJobSource._matches
    js = JobPosting("1", Platform.LEVER, "JavaScript Engineer", "c")
    java = JobPosting("2", Platform.LEVER, "Java Engineer", "c")
    assert not m(js, "Java", "", False)
    assert m(java, "Java", "", False)


def test_arbeitnow_counts_only_matching_postings_for_pagination(cfg):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        page = int(request.url.params.get("page", "1"))
        # 100 non-matching postings on each of the first 2 pages, match on page 3
        title = "Python Dev" if page == 3 else "Chef"
        jobs = [
            dict(ARBEITNOW["data"][0], slug=f"p{page}-{i}", title=title)
            for i in range(100 if page < 3 else 1)
        ]
        return httpx.Response(
            200,
            json={
                "data": jobs,
                "links": {
                    "next": f"https://www.arbeitnow.com/api/job-board-api?page={page + 1}"
                },
            },
        )

    d = ArbeitnowSource(
        cfg, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    jobs = d.search_jobs("python", limit=1)
    assert [j.external_id for j in jobs] == ["p3-0"]


def test_lever_description_and_all_locations(cfg):
    data = [
        {
            "id": "1",
            "text": "Engineer",
            "hostedUrl": "https://jobs.lever.co/acme/1",
            "categories": {"location": "Berlin", "allLocations": ["Berlin", "Paris"]},
            "descriptionPlain": "Opening text",
            "lists": [
                {"text": "Requirements", "content": "<li>Python</li><li>SQL</li>"}
            ],
            "additionalPlain": "Closing text",
        }
    ]
    [p] = LeverSource(cfg, client=_client({})).parse("acme", data)
    assert p.location == "Berlin; Paris"
    assert "Opening text" in p.description
    assert "Requirements" in p.description and "Python" in p.description
    assert "Closing text" in p.description
    m = ApiJobSource._matches
    assert m(p, "engineer", "paris", False)


def test_location_filter_us_does_not_match_australia():
    from job_agent.platforms.api.base import ApiJobSource
    from job_agent.platforms.base import JobPosting

    def post(loc):
        return JobPosting(
            external_id="1",
            platform="greenhouse",
            title="Dev",
            company="C",
            location=loc,
            description="",
            url="u",
        )

    assert not ApiJobSource._matches(post("Sydney, Australia"), "", "US", False)
    assert ApiJobSource._matches(post("New York, US"), "", "US", False)
    assert ApiJobSource._matches(post("Remote - US"), "", "us", False)


def test_html_to_text_keeps_escaped_text_and_decodes_escaped_html():
    from job_agent.platforms.api.base import html_to_text

    assert html_to_text("<p>Use &lt;vector&gt; here</p>") == "Use <vector> here"
    assert html_to_text("&lt;p&gt;Hello &amp; bye&lt;/p&gt;") == "Hello & bye"


def test_ashby_hybrid_is_not_remote():
    from job_agent.platforms.api.boards import _ashby_remote

    assert not _ashby_remote({"workplaceType": "Hybrid", "isRemote": True}, "")
    assert _ashby_remote({"workplaceType": "Remote", "isRemote": False}, "")
    assert _ashby_remote({"isRemote": True}, "")


def test_mixed_escaped_and_real_html():
    from job_agent.platforms.api.base import html_to_text

    out = html_to_text("&lt;p&gt;Build APIs&lt;/p&gt;<p>Attribution</p>")
    assert "<" not in out and "Build APIs" in out and "Attribution" in out
    assert html_to_text("a &lt;vector&gt; b") == "a <vector> b"


def test_restricted_anywhere_is_not_worldwide():
    from job_agent.platforms.api.base import _is_worldwide

    assert _is_worldwide("anywhere in the world")
    assert _is_worldwide("anywhere")
    assert not _is_worldwide("anywhere in the us")
    assert not _is_worldwide("anywhere outside the us")
    assert not _is_worldwide("anywhere outside of europe")
    assert _is_worldwide("anywhere in the world")


def test_negated_remote_is_not_remote():
    from job_agent.platforms.api.boards import _is_remote

    assert not _is_remote("On-site (not remote)")
    assert not _is_remote("Non-remote, Berlin")
    assert _is_remote("Remote")
    assert _is_remote("Berlin or Remote")
    assert _is_remote("On-site", "Remote - US")


def test_lever_workplace_type_overrides_location():
    from job_agent.platforms.api.boards import _lever_remote

    assert not _lever_remote({"workplaceType": "hybrid"}, "Remote / Berlin")
    assert _lever_remote({"workplaceType": "remote"}, "Berlin")
    assert _lever_remote({"workplaceType": "unspecified"}, "Remote")


def test_weworkremotely_enabled_only_keeps_default_category(tmp_path, monkeypatch):
    from job_agent.config import load_settings

    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    ov = tmp_path / "o.yaml"
    ov.write_text("platforms:\n  weworkremotely:\n    enabled: true\n")
    cfg = load_settings(ov).platforms.weworkremotely
    assert cfg.enabled and cfg.categories == ["remote-programming-jobs"]


def test_missing_board_slugs_do_not_open_circuit_breaker(cfg):
    cfg.platforms.greenhouse.companies = ["bad1", "bad2", "bad3", "acme"]
    d = GreenhouseSource(cfg, client=_client({"boards/acme": _json(GREENHOUSE)}))
    jobs = d.search_jobs("python")
    assert [j.title for j in jobs] == ["Python Backend Engineer"]


def test_all_boards_failing_raises(cfg):
    cfg.platforms.greenhouse.companies = ["bad1", "bad2"]
    d = GreenhouseSource(cfg, client=_client({}))
    with pytest.raises(RuntimeError, match="all 2"):
        d.search_jobs("python")


def test_remote_location_is_work_mode_filter(cfg):
    d = GreenhouseSource(
        cfg, client=_client({"boards-api.greenhouse.io": _json(GREENHOUSE)})
    )
    # "Remote - US" is remote; London (non-remote) must not match "Remote".
    assert [j.title for j in d.search_jobs("", location="Remote")] == [
        "Python Backend Engineer"
    ]


def test_location_exclusion_rejects_requested_country():
    from job_agent.platforms.api.base import ApiJobSource
    from job_agent.platforms.base import JobPosting

    def mk(loc):
        return JobPosting(
            "1", Platform.REMOTIVE, "Python Dev", "c", location=loc, remote=True
        )

    m = ApiJobSource._matches
    assert not m(mk("Worldwide except Germany"), "python", "Germany", False)
    assert m(mk("Germany"), "python", "Germany", False)
    assert m(mk("Worldwide"), "python", "Germany", False)


def test_remotive_fetched_once_for_many_keywords(cfg):
    calls = []
    d = RemotiveSource(
        cfg, client=_client({"remotive.com/api": _json(REMOTIVE)}, calls)
    )
    for kw in ("python", "django", "backend", "sales"):
        d.search_jobs(kw)
    assert len(calls) == 1


def test_disk_cache_serves_second_instance_without_network(cfg):
    calls = []
    RemoteOKSource(
        cfg, client=_client({"remoteok.com/api": _json(REMOTEOK)}, calls)
    ).search_jobs("python")
    d2 = RemoteOKSource(
        cfg, client=_client({"remoteok.com/api": _json(REMOTEOK)}, calls)
    )
    assert len(d2.search_jobs("python")) == 1
    assert len(calls) == 1


def test_disk_cache_expires(cfg, monkeypatch):
    calls = []
    RemoteOKSource(
        cfg, client=_client({"remoteok.com/api": _json(REMOTEOK)}, calls)
    ).search_jobs("python")
    monkeypatch.setenv("JOB_AGENT_FEED_CACHE_TTL", "0")
    RemoteOKSource(
        cfg, client=_client({"remoteok.com/api": _json(REMOTEOK)}, calls)
    ).search_jobs("python")
    assert len(calls) == 2


def test_arbeitnow_uses_postings_own_remote_flag(cfg):
    """Shape taken from the live API: city-only + remote=false is not remote."""
    base = {
        "company_name": "X",
        "description": "d",
        "url": "https://www.arbeitnow.com/jobs/x",
        "tags": [],
        "job_types": [],
    }
    data = {
        "data": [
            dict(base, slug="a", title="Dev", location="Munich", remote=False),
            dict(base, slug="b", title="Dev", location="Winterthur", remote=False),
            dict(base, slug="c", title="Dev", location="Berlin", remote=True),
            dict(base, slug="d", title="Dev", location="Homeoffice", remote=True),
            dict(base, slug="e", title="Dev", location="Remote", remote=False),
            dict(base, slug="f", title="Dev", location="Hamburg"),  # no flag
        ],
        "links": {"next": None},
    }
    d = ArbeitnowSource(cfg, client=_client({"arbeitnow.com/api": _json(data)}))
    got = {j.external_id: j.remote for j in d.parse(data)}
    assert got == {
        "a": False,
        "b": False,
        "c": True,
        "d": True,
        "e": True,  # location text says "Remote"
        "f": False,
    }


def test_prefetch_runs_sources_concurrently_with_failure_isolation(cfg, monkeypatch):
    import threading
    import time as _time

    from job_agent.orchestrator import pipeline

    cfg.discovery.source_timeout_seconds = 1
    started = []

    class Fast:
        def __init__(self, n):
            self.n = n

        def prefetch(self):
            started.append(threading.get_ident())
            _time.sleep(0.3)
            return self.n

        def close(self):
            pass

    class Boom(Fast):
        def prefetch(self):
            raise RuntimeError("down")

    class Hang(Fast):
        def prefetch(self):
            _time.sleep(5)

    made = {"remotive": Fast(1), "arbeitnow": Boom(0), "remoteok": Hang(0)}
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda name, s, b: made[name])
    t0 = _time.monotonic()
    drivers, errors = pipeline.prefetch_api_sources(
        cfg, ["remotive", "arbeitnow", "remoteok", "linkedin"]
    )
    assert _time.monotonic() - t0 < 4  # parallel; the hung source sleeps 5s
    assert set(drivers) == {"remotive"}
    assert "down" in errors["arbeitnow"]
    assert "timed out" in errors["remoteok"]
    assert "linkedin" not in errors


def test_zero_results_after_location_filter_is_explained(cfg):
    onsite = [
        {
            "id": f"id{i}",
            "text": "Software Engineer",
            "hostedUrl": f"https://jobs.lever.co/acme/{i}",
            "categories": {"location": "New York"},
            "descriptionPlain": "x",
            "workplaceType": "onsite",
        }
        for i in range(3)
    ]
    d = LeverSource(cfg, client=_client({"api.lever.co": _json(onsite)}))
    for loc in ("Remote", "Lagos, Nigeria"):
        assert d.search_jobs("Software Engineer", loc, False, 500) == []
    assert d.discovery_summary() == "3 postings in feed, 3 outside the location filter"
