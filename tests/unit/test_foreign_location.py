"""Foreign-city eligibility rule: on-site jobs abroad are skipped pre-AI."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import job_agent.main as main_mod
from job_agent.config import DiscoveryConfig, Settings
from job_agent.db.models import Job, JobStatus, Platform
from job_agent.db.session import get_session, init_db, reset_engine
from job_agent.orchestrator.pipeline_steps import reapply_filters
from job_agent.orchestrator.prefilter import check_foreign_location, prefilter_posting
from job_agent.utils.geo import canonical_country, resolve_location

NG = {"search": {"country": "Nigeria"}}


def _skip(location, remote=False, profile=NG):
    return check_foreign_location(location, remote, profile)


@pytest.mark.parametrize(
    "location,country",
    [
        ("Luxor, Egypt", "Egypt"),
        ("Cairo, Egypt", "Egypt"),
        ("Islamabad, Pakistan", "Pakistan"),
        ("Islamabad", "Pakistan"),
        ("Hanoi, Vietnam", "Vietnam"),
        ("Hanoi", "Vietnam"),
        ("Provo, UT", "United States"),
        ("McLean, VA", "United States"),
        ("McLean, VA, United States", "United States"),
        ("Austin, Texas", "United States"),
        ("New York, NY, USA", "United States"),
        ("San Francisco Bay Area", "United States"),
        ("Berlin", "Germany"),
        ("Munich, Bavaria, Germany", "Germany"),
        ("London, UK", "United Kingdom"),
        ("Toronto, ON", "Canada"),
        ("Bengaluru, Karnataka, India", "India"),
        ("Tbilisi, Georgia", "Georgia"),
        ("Georgia", "Georgia"),  # country or state: foreign either way
        ("Atlanta, GA", "United States"),
        ("Dubai, UAE", "United Arab Emirates"),
        ("Hybrid - Berlin, Germany", "Germany"),  # hybrid counts as on-site
        ("Hybrid in Hanoi", "Vietnam"),
        ("Zürich, Switzerland", "Switzerland"),
        ("Egypt", "Egypt"),
        ("Pakistan", "Pakistan"),
        ("DE", "Germany"),
    ],
)
def test_onsite_foreign_skipped(location, country):
    skip = _skip(location)
    assert skip is not None, location
    assert skip.code == "location"
    assert f"On-site in {skip.country} (profile country: Nigeria)" == skip.reason
    if location not in {"Georgia", "DE"}:
        assert skip.country == country


@pytest.mark.parametrize(
    "location",
    [
        "Lagos",
        "Lagos, Nigeria",
        "Abuja",
        "Abuja, FCT",
        "Lagos State, Nigeria",
        "Ikeja, Lagos",
        "Port Harcourt, Rivers",
        "Nigeria",
        "NG",
        "Lagos, NG",
        "Lagos or London",  # one candidate is home
        "Remote (Nigeria)",
        "Remote - Nigeria",
        "Remote",
        "Remote, Worldwide",
        "Worldwide",
        "Anywhere",
        "Global",
        "Africa",
        "EMEA",
        "Remote - Africa",
        "Remote - EMEA",
        "Europe",
        "Hybrid",
        "",
        "Springfield",  # ambiguous: unknown never skipped
        "Remote - US",  # region logic's job, not this rule's
        "Remote - US or Canada",
        "United States (Remote)",
        "Somewhere Unknown",
    ],
)
def test_nigeria_correct_and_unknown_kept(location):
    # remote flag set where the text says remote; either way must be kept
    assert _skip(location) is None
    assert _skip(location, remote=True) is None


@pytest.mark.parametrize(
    "location,country",
    [
        ("Remote in Orlando, FL", "United States"),
        ("Remote - Germany", "Germany"),
        ("Remote, Germany", "Germany"),
        ("Remote (Berlin)", "Germany"),
        ("Remote - Vietnam", "Vietnam"),
        ("Fully Remote in Toronto, ON", "Canada"),
    ],
)
def test_remote_tied_to_foreign_place_skipped(location, country):
    skip = _skip(location, remote=True)
    assert skip is not None, location
    assert skip.country == country
    assert skip.reason == f"Remote role tied to {country} (profile country: Nigeria)"


@pytest.mark.parametrize(
    "location",
    [
        "Remote - Germany or Nigeria",
        "Remote - Germany, Nigeria",
        "Remote, anywhere in the world",
        "Remote - Worldwide (Germany preferred)",
    ],
)
def test_remote_foreign_but_home_or_worldwide_kept(location):
    assert _skip(location, remote=True) is None


def test_remote_flag_without_location_text_kept():
    # Remote boards often show the company HQ; only explicit ties are skipped.
    assert _skip("Berlin, Germany", remote=True) is None


def test_hybrid_foreign_is_onsite_even_if_flagged_remote():
    assert _skip("Hybrid - Berlin", remote=True) is not None


def test_georgia_resolution():
    assert resolve_location("Georgia") == [["United States", "Georgia"]]
    # Georgia profile keeps the country, skips nothing for a Tbilisi job
    ge = {"search": {"country": "Georgia"}}
    assert check_foreign_location("Tbilisi, Georgia", False, ge) is None
    assert check_foreign_location("Georgia", False, ge) is None
    assert check_foreign_location("Atlanta, GA", False, ge) is not None
    # US profile keeps both US meanings of Georgia
    us = {"search": {"country": "United States"}}
    assert check_foreign_location("Georgia", False, us) is None
    assert check_foreign_location("Atlanta, GA", False, us) is None
    assert check_foreign_location("Toronto, ON", False, us) is not None


def test_ambiguous_codes_keep_home_country():
    india = {"search": {"country": "India"}}
    assert check_foreign_location("Springfield, IN", False, india) is None
    canada = {"search": {"country": "Canada"}}
    assert check_foreign_location("Springfield, CA", False, canada) is None
    assert check_foreign_location("Provo, UT", False, canada) is not None


def test_canonical_country():
    assert canonical_country("Nigeria") == "Nigeria"
    assert canonical_country("ng") == "Nigeria"
    assert canonical_country("USA") == "United States"
    assert canonical_country("Atlantis") is None


def test_profile_options():
    off = {"search": {"country": "Nigeria", "relocation_ok": True}}
    assert check_foreign_location("Luxor, Egypt", False, off) is None
    allow = {"search": {"country": "Nigeria", "relocation_countries": ["Egypt"]}}
    assert check_foreign_location("Luxor, Egypt", False, allow) is None
    assert check_foreign_location("Hanoi, Vietnam", False, allow) is not None
    auth = {"search": {"country": "Nigeria", "work_authorization": ["Canada"]}}
    assert check_foreign_location("Toronto, ON", False, auth) is None
    # no country / unknown country: never guess
    assert check_foreign_location("Luxor, Egypt", False, {"search": {}}) is None
    assert check_foreign_location("Luxor, Egypt", False, {}) is None
    unk = {"search": {"country": "Narnia"}}
    assert check_foreign_location("Luxor, Egypt", False, unk) is None


def _posting(location, remote=False):
    return SimpleNamespace(
        title="Backend Engineer", location=location, remote=remote, region=""
    )


def test_prefilter_posting_integration_and_toggle():
    cfg = DiscoveryConfig()
    skip = prefilter_posting(_posting("Luxor, Egypt"), NG, cfg)
    assert skip and skip.reason == "On-site in Egypt (profile country: Nigeria)"
    assert prefilter_posting(_posting("Lagos"), NG, cfg) is None
    off = DiscoveryConfig(foreign_location_filter=False)
    assert prefilter_posting(_posting("Luxor, Egypt"), NG, off) is None
    # restricted-remote phrasing still handled by the region filter
    s = prefilter_posting(_posting("Remote - US", remote=True), NG, cfg)
    assert s and s.code == "region"


# -- reapply-filters ---------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 't.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s, settings, tmp_path
    s.close()
    reset_engine()


def _job(i, status, location, remote=False, **kw):
    return Job(
        external_id=f"f{i}",
        platform=Platform.LINKEDIN,
        title="Backend Engineer",
        company=f"Co{i}",
        location=location,
        remote=remote,
        status=status,
        **kw,
    )


def test_reapply_skips_unreviewed_only_and_counts_by_country(env):
    s, _, _ = env
    rows = [
        _job(1, JobStatus.QUEUED, "Luxor, Egypt"),
        _job(2, JobStatus.MATCHED, "Cairo, Egypt"),
        _job(3, JobStatus.DISCOVERED, "Provo, UT"),
        _job(4, JobStatus.QUEUED, "Lagos, Nigeria"),
        _job(5, JobStatus.QUEUED, "Remote in Orlando, FL", remote=True),
        _job(6, JobStatus.APPROVED, "Luxor, Egypt"),
        _job(7, JobStatus.APPLIED, "Hanoi, Vietnam"),
        _job(8, JobStatus.SKIPPED, "Hanoi, Vietnam"),
        _job(9, JobStatus.QUEUED, "Hanoi, Vietnam", bookmarked=True),
        _job(10, JobStatus.QUEUED, "Remote", remote=True),
    ]
    s.add_all(rows)
    s.commit()
    dry = reapply_filters(s, NG, DiscoveryConfig(), apply=False)
    assert dry["skipped"] == 4
    assert dry["by_country"] == {"Egypt": 2, "United States": 2}
    assert all(
        j.status != JobStatus.SKIPPED for j in s.query(Job).filter(Job.id <= 5).all()
    )
    out = reapply_filters(s, NG, DiscoveryConfig(), apply=True)
    assert out["skipped"] == 4
    by_ext = {j.external_id: j for j in s.query(Job).all()}
    for ext in ("f1", "f2", "f3", "f5"):
        assert by_ext[ext].status == JobStatus.SKIPPED
    assert by_ext["f1"].skip_reason == "On-site in Egypt (profile country: Nigeria)"
    assert by_ext["f4"].status == JobStatus.QUEUED
    assert by_ext["f6"].status == JobStatus.APPROVED
    assert by_ext["f7"].status == JobStatus.APPLIED
    assert by_ext["f9"].status == JobStatus.QUEUED  # bookmarked
    assert by_ext["f10"].status == JobStatus.QUEUED


def test_cli_dry_run_reports_counts_by_country(env, tmp_path, monkeypatch):
    s, settings, _ = env
    s.add_all(
        [
            _job(1, JobStatus.QUEUED, "Luxor, Egypt"),
            _job(2, JobStatus.QUEUED, "Cairo, Egypt"),
            _job(3, JobStatus.QUEUED, "Hanoi, Vietnam"),
        ]
    )
    s.commit()
    prof = tmp_path / "p.yaml"
    prof.write_text("personal:\n  name: T\nsearch:\n  country: Nigeria\nskills: {}\n")
    monkeypatch.setattr(
        main_mod, "load_settings", lambda *a, **k: settings, raising=False
    )
    res = CliRunner().invoke(
        main_mod.cli,
        ["reapply-filters", "-p", str(prof), "--dry-run"],
        obj={"settings": settings},
    )
    assert res.exit_code == 0, res.output
    assert "would skip 3" in res.output
    assert "Egypt: 2" in res.output
    assert "Vietnam: 1" in res.output
    s.expire_all()
    assert s.query(Job).filter(Job.status == JobStatus.QUEUED).count() == 3
