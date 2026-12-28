"""Round 16 dogfooding: discovery quality (dates, pay, regions, boards) and Jobs page."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from job_agent.config import Settings
from job_agent.dashboard.app import create_app
from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Base,
    Job,
    JobStatus,
    MatchResult,
    Platform,
)
from job_agent.db.session import get_engine, get_session, reset_engine
from job_agent.platforms.api.base import API_PLATFORMS, html_to_text, parse_posted
from tests.unit.test_api_sources import _client, _json


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def cfg(settings):
    for name in API_PLATFORMS:
        getattr(settings.platforms, name).max_requests_per_minute = 6000
    return settings


# ---- posting dates ---------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-11-06T10:32:55-05:00", datetime(2026, 11, 6, 15, 32, 55)),
        ("2026-12-19T06:47:34.720+00:00", datetime(2026, 12, 19, 6, 47, 34, 720000)),
        ("2026-12-18T17:17:18", datetime(2026, 12, 18, 17, 17, 18)),
        ("2026-12-18T17:17:18Z", datetime(2026, 12, 18, 17, 17, 18)),
        ("Fri, 27 Nov 2026 18:31:59 +0000", datetime(2026, 11, 27, 18, 31, 59)),
        (1798062010, datetime(2026, 12, 23, 21, 40, 10)),
        ("1786469891368", datetime(2026, 8, 11, 17, 38, 11, 368000)),
        (None, None),
        ("", None),
        ("soon", None),
        (True, None),
        (0, None),
    ],
)
def test_parse_posted(value, expected):
    assert parse_posted(value) == expected


def test_parse_posted_clamps_future_dates():
    future = (_now() + timedelta(days=30)).isoformat()
    got = parse_posted(future)
    assert got is not None and got <= _now()


def test_every_source_records_the_posting_date(cfg):
    from job_agent.platforms.api.aggregators import (
        ArbeitnowSource,
        RemoteOKSource,
        RemotiveSource,
        WeWorkRemotelySource,
    )
    from job_agent.platforms.api.boards import (
        AshbySource,
        GreenhouseSource,
        LeverSource,
    )

    gh = GreenhouseSource(cfg, client=_client({})).parse(
        "acme",
        {
            "jobs": [
                {
                    "id": 1,
                    "title": "T",
                    "first_published": "2024-12-20T13:53:38-05:00",
                    "updated_at": "2026-12-10T15:06:58-05:00",
                }
            ]
        },
    )
    # The original publication, not the last edit.
    assert gh[0].posted_at == datetime(2024, 12, 20, 18, 53, 38)
    lever = LeverSource(cfg, client=_client({})).parse(
        "acme", [{"id": "1", "text": "T", "createdAt": 1786469891368}]
    )
    assert lever[0].posted_at.year == 2026
    ashby = AshbySource(cfg, client=_client({})).parse(
        "acme",
        {"jobs": [{"id": "1", "title": "T", "publishedAt": "2026-12-19T06:47:34Z"}]},
    )
    assert ashby[0].posted_at == datetime(2026, 12, 19, 6, 47, 34)
    rem = RemotiveSource(cfg, client=_client({})).parse(
        {"jobs": [{"id": 1, "title": "T", "publication_date": "2026-12-18T17:17:18"}]}
    )
    assert rem[0].posted_at == datetime(2026, 12, 18, 17, 17, 18)
    arb = ArbeitnowSource(cfg, client=_client({})).parse(
        {"data": [{"slug": "s", "title": "T", "created_at": 1798062010}]}
    )
    assert arb[0].posted_at is not None
    rok = RemoteOKSource(cfg, client=_client({})).parse(
        [{}, {"id": 5, "position": "T", "epoch": 1798062010}]
    )
    assert rok[0].posted_at is not None
    wwr = WeWorkRemotelySource(cfg, client=_client({})).parse(
        "<rss><channel><item><title>Acme: Dev</title><link>u</link>"
        "<pubDate>Fri, 27 Nov 2026 18:31:59 +0000</pubDate></item></channel></rss>"
    )
    assert wwr[0].posted_at == datetime(2026, 11, 27, 18, 31, 59)


def test_job_extras_carry_the_posting_date():
    from job_agent.orchestrator.pipeline import _job_extras
    from job_agent.platforms.base import JobPosting

    when = datetime(2026, 12, 1)
    p = JobPosting("1", Platform.LEVER, "T", "C", posted_at=when)
    assert _job_extras(p)["posted_at"] == when


def test_old_jobs_table_gains_posted_at(tmp_path):
    import sqlalchemy

    from job_agent.db.session import init_db, schema_needs_migration

    reset_engine()
    url = f"sqlite:///{tmp_path / 'old.db'}"
    eng = sqlalchemy.create_engine(url)
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.execute(sqlalchemy.text("ALTER TABLE jobs DROP COLUMN posted_at"))
    eng.dispose()
    s = Settings(_env_file=None, database_url=url)
    assert schema_needs_migration(s)
    init_db(s)
    assert not schema_needs_migration(s)
    reset_engine()


# ---- pay ranges and description text ----------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("The range is $150,000 - $200,000 USD.", "$150,000 - $200,000 USD"),
        ("Annual Salary:\n\n$222,800—$290,000 USD", "$222,800—$290,000 USD"),
        ("£60k–£75k per year", "£60k–£75k per year"),
        ("€70.000 to €90.000", "€70.000 to €90.000"),
        ("between $120K and $150K", "$120K and $150K"),
        ("$45 - $60 per hour", "$45 - $60 per hour"),
        ("We raised $10 million", None),
        ("Series B $20M-$30M", None),
        ("$5 - $10 off lunch", None),
        ("$1,000 signing bonus", None),
        ("$200,000 - $150,000", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_salary(text, expected):
    from job_agent.utils.job_text import extract_salary

    assert extract_salary(text) == expected


def test_html_to_text_decodes_entities_inside_escaped_html():
    raw = (
        "&lt;p&gt;Range:&amp;nbsp;$1&amp;mdash;$2 &amp;amp; more "
        "&amp;lt;vector&amp;gt; Tom &amp; Jerry&lt;/p&gt;"
    )
    assert html_to_text(raw) == "Range: $1—$2 & more <vector> Tom & Jerry"
    assert html_to_text("<p>a&nbsp;b</p>") == "a b"


def test_salary_falls_back_to_the_description_when_stored():
    import inspect

    from job_agent.orchestrator import pipeline

    # Both places that store a new job fill a missing salary from the text.
    assert inspect.getsource(pipeline).count("extract_salary(posting.description)") == 2


# ---- board slugs -----------------------------------------------------------


def test_missing_board_is_a_named_run_warning(cfg):
    from job_agent.platforms.api.boards import GreenhouseSource

    cfg.platforms.greenhouse.companies = ["acme", "typo-co"]
    d = GreenhouseSource(
        cfg,
        client=_client(
            {
                "boards/acme/": _json({"jobs": []}),
                "boards/typo-co/": httpx.Response(404),
            }
        ),
    )
    d.search_jobs("")
    assert d.source_warnings == [
        "Greenhouse board 'typo-co' was not found (404): check the slug in "
        "platforms.greenhouse.companies"
    ]


def test_board_display_names(cfg):
    from job_agent.platforms.api.boards import (
        AshbySource,
        company_from_slug,
        split_board_entry,
    )

    assert split_board_entry("openai=OpenAI") == ("openai", "OpenAI")
    assert split_board_entry(" ramp ") == ("ramp", "")
    assert company_from_slug("acme-corp") == "Acme Corp"
    assert company_from_slug("palantir") == "Palantir"

    cfg.platforms.ashby.companies = ["openai=OpenAI", "ramp"]
    data = {"jobs": [{"id": "1", "title": "Python Dev", "location": "Remote"}]}
    d = AshbySource(cfg, client=_client({"job-board/": _json(data)}))
    companies = sorted(j.company for j in d.search_jobs("python"))
    assert companies == ["OpenAI", "Ramp"]


def test_pipeline_reports_source_warnings():
    import inspect

    from job_agent.orchestrator import pipeline

    assert 'getattr(driver, "source_warnings", None)' in inspect.getsource(pipeline)


# ---- remote roles limited to one country -------------------------------------


@pytest.mark.parametrize(
    "loc,regions",
    [
        ("Remote, Poland", ["Poland"]),
        ("Remote - Israel", ["Israel"]),
        ("Remote - Germany or Netherlands", ["Germany", "Netherlands"]),
        ("Remote, Canada; Remote, United States", ["US", "Canada"]),
        ("Berlin, Germany", []),  # on-site: a place, not a restriction
        ("Remote (Worldwide)", []),
        ("Georgia, Remote", []),
    ],
)
def test_country_limited_remote_roles(loc, regions):
    from job_agent.utils.job_text import detect_regions

    assert detect_regions(loc) == regions


def test_country_limited_role_eligibility():
    from job_agent.orchestrator.prefilter import check_region

    us = {"search": {"country": "United States"}}
    pl = {"search": {"country": "Poland"}}
    eu = {"search": {"work_authorization": ["EU"]}}
    assert (
        check_region(["Poland"], us).reason
        == "Skipped: Poland-only role (not eligible)"
    )
    assert check_region(["Poland"], pl) is None
    assert check_region(["Poland"], eu) is None
    assert check_region(["Israel"], eu) is not None


def test_remote_board_country_location_is_still_not_remote():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("Germany", "Dev", remote_board=True)[0] is False


# ---- dashboard ---------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    from job_agent.dashboard.routes import actions

    reset_engine()
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "me.yaml").write_text("name: Me\n")
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url="sqlite:///:memory:",
        flask_secret_key="test",
    )
    Base.metadata.create_all(get_engine(settings))
    app = create_app(settings)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, settings
    reset_engine()


def _job(settings, ext, *, status=JobStatus.QUEUED, posted=None, found=None, **kw):
    s = get_session(settings)
    job = Job(
        external_id=ext,
        platform=kw.pop("platform", Platform.GREENHOUSE),
        title=kw.pop("title", f"Role {ext}"),
        company="Co",
        url=f"https://example.com/{ext}",
        status=status,
        posted_at=posted,
        **kw,
    )
    if found:
        job.discovered_at = found
    s.add(job)
    s.flush()
    s.add(MatchResult(job_id=job.id, score=0.8, reasoning="ok"))
    s.commit()
    jid = job.id
    s.close()
    return jid


def test_cards_show_posting_age_and_flag_stale_postings(env):
    c, settings = env
    _job(settings, "fresh", posted=_now() - timedelta(days=2))
    _job(settings, "old", posted=_now() - timedelta(days=400))
    _job(settings, "nodate")
    html = c.get("/?status=all").data.decode()
    assert html.count("posted <time") == 2
    assert html.count("job-stale") == 1
    assert "it may already be filled" in html
    assert "found <time" in html  # no source date: discovery time instead


def test_newest_posting_sort_and_paging(env, monkeypatch):
    from job_agent.dashboard.routes import feed

    c, settings = env
    monkeypatch.setattr(feed, "PER_PAGE", 2)
    base = _now() - timedelta(days=10)
    _job(settings, "a", posted=base + timedelta(days=1), title="A")
    _job(settings, "b", posted=base + timedelta(days=5), title="B")
    _job(settings, "c", posted=None, found=base + timedelta(days=3), title="C")
    _job(settings, "d", posted=base + timedelta(days=2), title="D")
    first = c.get("/?status=all&sort=posted").data.decode()
    assert first.index(">B<") < first.index(">C<")
    assert ">A<" not in first and ">D<" not in first
    import html as _html
    import re

    more = re.search(r'hx-get="(/\?after=[^"]+)"', first)
    assert more, "no Show more link"
    rest = c.get(
        _html.unescape(more.group(1)),
        headers={"HX-Request": "true", "HX-Target": "feed-more"},
    ).data.decode()
    assert rest.index(">D<") < rest.index(">A<")
    assert ">B<" not in rest and ">C<" not in rest
    assert "Newest posting" in first


def test_a_skipped_job_can_be_rescued_and_undone(env):
    c, settings = env
    jid = _job(settings, "s", status=JobStatus.SKIPPED, platform=Platform.LINKEDIN)
    html = c.get("/?status=skipped").data.decode()
    card = html.split(f'data-job-id="{jid}"')[1].split("</li>")[0]
    assert 'act-apply"' in card and "disabled" not in card.split("act-skip")[0]
    resp = c.post(f"/feed/{jid}/apply", data={"profile": "me.yaml"})
    toast = json.loads(resp.headers["HX-Trigger"])["toast"]
    assert resp.status_code == 200
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.APPROVED
    s.close()
    u = toast["undo"]
    undo = c.post(
        u["url"],
        data={k: u[k] for k in ("status", "from", "token", "clear_owner") if k in u},
    )
    assert undo.status_code == 200
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.SKIPPED
    s.close()


def test_skipped_api_job_can_be_marked_applied(env):
    c, settings = env
    jid = _job(settings, "api", status=JobStatus.SKIPPED)
    assert c.post(f"/feed/{jid}/mark-applied").status_code == 200
    s = get_session(settings)
    assert s.get(Job, jid).status == JobStatus.APPLIED
    s.close()


def _app(settings, job_id, status=ApplicationStatus.FAILED):
    s = get_session(settings)
    s.add(Application(job_id=job_id, status=status))
    s.commit()
    s.close()


def test_overview_total_and_csv_match_the_applications_tabs(env):
    c, settings = env
    jid = _job(settings, "x", status=JobStatus.APPLIED)
    _app(settings, jid, ApplicationStatus.SUBMITTED)
    _app(settings, 9999)  # job deleted
    _app(settings, 9998)  # job deleted

    import re

    overview = c.get("/overview").data.decode()
    total = re.search(
        r'stat-value">([\d,]+)</div>\s*<div class="stat-label"><a href="/applications"',
        overview,
    )
    assert total and total.group(1) == "1"  # deleted-job rows left out

    rows = list(csv.reader(io.StringIO(c.get("/applications/export").data.decode())))
    assert len(rows) == 2 and rows[1][1] == str(jid)
    deleted = c.get("/applications/export?status=job-deleted")
    rows = list(csv.reader(io.StringIO(deleted.data.decode())))
    assert {r[1] for r in rows[1:]} == {"9999", "9998"}
    assert "applications-job-deleted.csv" in deleted.headers["Content-Disposition"]
    failed = c.get("/applications/export?status=failed")
    assert len(list(csv.reader(io.StringIO(failed.data.decode())))) == 1
    page = c.get("/applications/?status=job-deleted").data.decode()
    assert "/applications/export?status=job-deleted" in page


def test_run_warnings_render_as_a_list():
    from job_agent.dashboard.formatting import run_message_items

    msg = "Completed with 2 warnings; Greenhouse board 'x' was not found; Lever down"
    assert run_message_items(msg) == [
        "Completed with 2 warnings",
        "Greenhouse board 'x' was not found",
        "Lever down",
    ]
    assert run_message_items("boom; with detail") == ["boom; with detail"]
    assert run_message_items("") == []


# ---- review follow-ups -------------------------------------------------------


@pytest.mark.parametrize(
    "loc,regions",
    [
        ("Remote, New Mexico", []),
        ("Remote, Mexico", ["Mexico"]),
        ("Remote, Northern Ireland", ["UK"]),
        ("Remote, Ireland", ["Ireland"]),
        ("Remote, Upper Turkeyfoot, PA", []),
        ("Remote, Türkiye", ["Turkey"]),
    ],
)
def test_country_names_need_whole_place_names(loc, regions):
    from job_agent.utils.job_text import detect_regions

    assert detect_regions(loc) == regions


def test_hourly_range_with_spaced_slash():
    from job_agent.utils.job_text import extract_salary

    assert extract_salary("$45 - $60 / hour") == "$45 - $60 / hour"


@pytest.mark.parametrize(
    "value", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"]
)
def test_parse_posted_survives_unrepresentable_dates(value):
    assert parse_posted(value) is None


def test_posting_extra_keeps_its_positional_slot():
    from job_agent.platforms.base import JobPosting

    p = JobPosting(
        "1", Platform.DICE, "T", "C", "", "", "", None, False, False, "", {"k": 1}
    )
    assert p.extra == {"k": 1} and p.posted_at is None


def test_rescued_skipped_job_is_picked_up_by_apply_approved(env):
    from job_agent.db.repository import JobRepository

    c, settings = env
    jid = _job(
        settings,
        "r",
        status=JobStatus.SKIPPED,
        platform=Platform.LINKEDIN,
        skip_reason="Skipped: none of your skills appear in the posting",
    )
    assert c.post(f"/feed/{jid}/apply", data={"profile": "me.yaml"}).status_code == 200
    s = get_session(settings)
    picked = JobRepository(s).list_by_status(
        JobStatus.APPROVED, limit=100, claimable_by="me"
    )
    assert [j.id for j in picked] == [jid]
    s.close()


@pytest.mark.parametrize(
    "loc,regions",
    [
        ("Remote, New\nMexico", []),
        ("Remote, Northern\n  Ireland", ["UK"]),
        ("Remote,\tMexico", ["Mexico"]),
    ],
)
def test_place_names_tolerate_any_whitespace(loc, regions):
    from job_agent.utils.job_text import detect_regions

    assert detect_regions(loc) == regions


@pytest.mark.parametrize(
    "text,expected",
    [
        ("$45 - $60 per Hour", "$45 - $60 per Hour"),
        ("£60K TO £75K", "£60K TO £75K"),
    ],
)
def test_salary_units_any_case(text, expected):
    from job_agent.utils.job_text import extract_salary

    assert extract_salary(text) == expected
