"""Title normalisation, dedupe keys, remote/region classification, pre-filters."""

from __future__ import annotations

import pytest

from job_agent.config import DiscoveryConfig
from job_agent.orchestrator.prefilter import (
    check_region,
    check_seniority,
    eligible_regions,
    prefilter_posting,
)
from job_agent.platforms.base import JobPosting
from job_agent.db.models import Platform
from job_agent.platforms.api.aggregators import (
    ArbeitnowSource,
    RemoteOKSource,
    RemotiveSource,
    WeWorkRemotelySource,
)
from job_agent.utils.job_text import (
    classify_remote,
    dedupe_key,
    detect_regions,
    normalize_title,
)


@pytest.mark.parametrize(
    "raw",
    [
        "Backend Engineer (m/w/d)",
        "Backend Engineer (m/f/d)",
        "Backend Engineer (f/m/x)",
        "Backend Engineer [w/m/d]",
        "Backend Engineer m/w/d",
        "Backend  Engineer - (all genders)",
        "BACKEND ENGINEER!",
        "Backend Engineer (gn)",
    ],
)
def test_normalize_title_strips_gender_tags_and_punctuation(raw):
    assert normalize_title(raw) == "backend engineer"


def test_normalize_title_keeps_meaningful_tokens():
    assert normalize_title("C++ / C# Developer") == "c++ c# developer"
    assert normalize_title("CI/CD Engineer") == "ci cd engineer"
    assert normalize_title("Senior Plugin Developer") == "senior plugin developer"


def test_dedupe_key_company_title_location():
    a = dedupe_key("Backend Engineer (m/w/d)", "Acme GmbH", "Berlin")
    b = dedupe_key("backend engineer (f/m/x)", "ACME GmbH", "berlin")
    assert a == b
    assert a != dedupe_key("Backend Engineer", "Acme GmbH", "Munich")
    assert dedupe_key("X", "Y", "") == dedupe_key("X", "Y", "Worldwide")


@pytest.mark.parametrize(
    "loc,expected",
    [
        ("Asia Only", ["Asia"]),
        ("US Only", ["US"]),
        ("EMEA only", ["EMEA"]),
        ("Europe", ["Europe"]),
        ("Remote - US or Canada", ["US", "Canada"]),
        ("Worldwide", []),
        ("Worldwide (excluding US)", []),
        ("Munich", []),
        ("", []),
    ],
)
def test_detect_regions(loc, expected):
    assert sorted(detect_regions(loc)) == sorted(expected)


def test_classify_remote_structured_fields_win():
    assert classify_remote("Berlin", workplace_type="Hybrid") == (False, [])
    assert classify_remote("Berlin", workplace_type="Remote")[0] is True
    assert classify_remote("Remote", structured_remote=False)[0] is True  # text says so
    assert classify_remote("Munich", structured_remote=False) == (False, [])


def test_classify_remote_tokens_and_negation():
    assert classify_remote("Remote - US")[0] is True
    assert classify_remote("Berlin", "Remote Sensing Engineer")[0] is False
    assert classify_remote("On-site (not remote)")[0] is False
    assert classify_remote("Hybrid - Remote friendly")[0] is False


def test_remote_board_is_not_blanket_remote():
    # remote-only boards: blank/worldwide/region-only locations are remote ...
    assert classify_remote("", remote_board=True)[0] is True
    assert classify_remote("Worldwide", remote_board=True)[0] is True
    assert classify_remote("Asia Only", remote_board=True) == (True, ["Asia"])
    # ... a concrete city is not
    assert classify_remote("Munich", remote_board=True)[0] is False
    assert classify_remote("Winterthur", remote_board=True)[0] is False


def _remotive_job(loc):
    return {
        "id": 1,
        "title": "Backend Engineer",
        "company_name": "Co",
        "candidate_required_location": loc,
        "description": "d",
        "url": "https://remotive.com/x",
        "tags": [],
        "category": "Software",
    }


def test_aggregators_compute_remote_and_region(tmp_path):
    cfg = _settings()
    src = RemotiveSource(cfg)
    jobs = {
        j.location: j
        for j in src.parse(
            {
                "jobs": [
                    _remotive_job(loc) for loc in ("Munich", "Asia Only", "Worldwide")
                ]
            }
        )
    }
    assert jobs["Munich"].remote is False and jobs["Munich"].region == ""
    assert jobs["Asia Only"].remote is True and jobs["Asia Only"].region == "Asia"
    assert jobs["Worldwide"].remote is True and jobs["Worldwide"].region == ""
    an = ArbeitnowSource(cfg).parse(
        {
            "data": [
                {
                    "slug": "a",
                    "title": "Dev",
                    "location": "Winterthur",
                    "remote": False,
                },
                {"slug": "b", "title": "Dev", "location": "Europe", "remote": True},
            ]
        }
    )
    assert [(j.remote, j.region) for j in an] == [(False, ""), (True, "Europe")]
    ro = RemoteOKSource(cfg).parse(
        [
            {},
            {
                "id": 5,
                "position": "Dev",
                "company": "C",
                "location": "US Only",
                "url": "u",
            },
        ]
    )
    assert (ro[0].remote, ro[0].region) == (True, "US")
    wwr = WeWorkRemotelySource(cfg).parse(
        "<rss><channel><item><title>Co: Dev</title><link>l</link><guid>g</guid>"
        "<region>Asia Only</region><description>d</description></item></channel></rss>"
    )
    assert (wwr[0].remote, wwr[0].region) == (True, "Asia")


def _settings():
    from job_agent.config import Settings

    return Settings(_env_file=None, database_url="sqlite:///:memory:")


# -- seniority / region ------------------------------------------------------


@pytest.mark.parametrize(
    "title,level,skipped",
    [
        ("Staff Software Engineer", "mid", True),
        ("Principal Engineer", "mid", True),
        ("Director of Engineering", "mid", True),
        ("VP Engineering", "senior", True),
        ("Head of Platform", "mid", True),
        ("Senior Software Engineer", "mid", False),
        ("Tech Lead", "mid", False),
        ("Staff Software Engineer", "senior", False),  # conservative
        ("Principal Engineer", "senior", True),
        ("Staff Software Engineer", "", False),  # profile level unknown
        ("Chief of Staff", "mid", False),
        ("Software Engineer", "mid", False),
    ],
)
def test_seniority(title, level, skipped):
    skip = check_seniority(title, level, 3)
    assert (skip is not None) is skipped
    if skip and "Staff" in title and "Principal" not in title:
        assert skip.reason == "Skipped: Staff+ role"


def test_eligible_regions_from_country_and_authorisation():
    ng = eligible_regions({"search": {"country": "Nigeria"}})
    assert {"Africa", "EMEA"} <= ng and "US" not in ng
    de = eligible_regions({"search": {"country": "Germany"}})
    assert {"EU", "Europe", "EMEA"} <= de
    both = eligible_regions({"search": {"work_authorization": ["USA", "Canada"]}})
    assert {"US", "Canada", "North America"} <= both
    assert eligible_regions({"search": {}}) == set()


def test_region_check_conservative():
    profile = {"search": {"country": "Nigeria"}}
    assert (
        check_region(["US"], profile).reason == "Skipped: US-only role (not eligible)"
    )
    assert check_region(["Asia"], profile) is not None
    assert check_region(["EMEA"], profile) is None
    assert (
        check_region(["US", "Africa"], profile) is None
    )  # any eligible region keeps it
    assert check_region([], profile) is None
    assert check_region(["US"], {"search": {}}) is None  # unknown country: keep


def test_prefilter_posting_respects_config():
    p = JobPosting(
        external_id="1",
        platform=Platform.GREENHOUSE,
        title="Staff Engineer",
        company="C",
        location="US Only",
    )
    profile = {"search": {"experience_level": "mid", "country": "Nigeria"}}
    assert prefilter_posting(p, profile, DiscoveryConfig()).code == "seniority"
    off = DiscoveryConfig(seniority_filter=False)
    assert prefilter_posting(p, profile, off).code == "region"
    none = DiscoveryConfig(seniority_filter=False, region_filter=False)
    assert prefilter_posting(p, profile, none) is None


def test_detect_regions_countries_and_exclusions():
    assert detect_regions("Luxor, Egypt") == ["Africa"]
    assert detect_regions("Remote (excluding Nigeria)") == []


def test_remote_board_region_exclusion_and_concrete_country():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("US (except Alaska)", remote_board=True)[0] is True
    assert classify_remote("Luxor, Egypt", remote_board=True)[0] is False
    assert classify_remote("Africa", remote_board=True)[0] is True


def test_detect_regions_keeps_affirmative_before_exclusion():
    from job_agent.utils.job_text import detect_regions

    assert detect_regions("Remote - US (except Alaska)") == ["US"]
    assert detect_regions("Worldwide (excluding US)") == []
    assert detect_regions("excluding Nigeria") == []
    assert detect_regions("Remote - US (except Alaska), Canada") == ["US", "Canada"]
    assert detect_regions("Remote - Worldwide (excluding US), Canada") == []
    assert detect_regions("Remote (US only, except Alaska)") == ["US"]
    assert detect_regions("Remote - US (except Alaska (AK)), Canada") == [
        "US",
        "Canada",
    ]


def test_excluded_region_is_not_a_remote_signal():
    from job_agent.utils.job_text import classify_remote

    assert (
        classify_remote("Luxor, Egypt (excluding Europe)", remote_board=True)[0]
        is False
    )
