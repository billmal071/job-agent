"""reapply-filters: stale stored jobs are skipped, acted-on jobs untouched."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

import job_agent.main as main_mod
from job_agent.config import DiscoveryConfig, Settings
from job_agent.db.models import Job, JobStatus, Platform
from job_agent.db.session import get_session, init_db, reset_engine
from job_agent.orchestrator.pipeline_steps import (
    reapply_filters,
    repair_duplicated_text,
)

PROFILE = {
    "name": "me",
    "search": {"country": "United States", "experience_level": "senior"},
}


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


def _job(i, status=JobStatus.MATCHED, location="Indore, India", **kw):
    return Job(
        external_id=f"x{i}",
        platform=Platform.LINKEDIN,
        title=kw.pop("title", "Backend Engineer"),
        company=kw.pop("company", f"Co{i}"),
        location=location,
        status=status,
        profile_name=kw.pop("profile_name", "me"),
        **kw,
    )


def test_skips_only_unreviewed_failing_jobs(env):
    s, _, _ = env
    jobs = {
        "stale": _job(1),
        "discovered": _job(2, JobStatus.DISCOVERED, "Luxor, Egypt"),
        "ok": _job(3, location="Austin, TX, United States"),
        "applied": _job(4, JobStatus.APPLIED),
        "queued": _job(5, JobStatus.QUEUED),
        "skipped": _job(6, JobStatus.SKIPPED),
        "saved": _job(7, bookmarked=True),
    }
    s.add_all(jobs.values())
    s.commit()

    dry = reapply_filters(s, PROFILE, DiscoveryConfig(), profile_id="me", apply=False)
    assert dry == {"checked": 3, "skipped": 2}
    assert jobs["stale"].status == JobStatus.MATCHED

    out = reapply_filters(s, PROFILE, DiscoveryConfig(), profile_id="me", apply=True)
    assert out["skipped"] == 2
    assert jobs["stale"].status == JobStatus.SKIPPED
    assert jobs["stale"].skip_reason
    assert jobs["discovered"].status == JobStatus.SKIPPED
    assert jobs["ok"].status == JobStatus.MATCHED
    assert jobs["applied"].status == JobStatus.APPLIED
    assert jobs["queued"].status == JobStatus.QUEUED
    assert not jobs["skipped"].skip_reason
    assert jobs["saved"].status == JobStatus.MATCHED

    # idempotent
    assert (
        reapply_filters(s, PROFILE, DiscoveryConfig(), profile_id="me", apply=True)[
            "skipped"
        ]
        == 0
    )


def test_unknown_profile_country_never_skips(env):
    s, _, _ = env
    s.add(_job(1))
    s.commit()
    out = reapply_filters(
        s, {"name": "me", "search": {}}, DiscoveryConfig(), profile_id="me", apply=True
    )
    assert out == {"checked": 1, "skipped": 0}


def test_repair_duplicated_text(env):
    s, _, _ = env
    j = _job(
        1, location="Austin, TX\nAustin, TX", title="Dev\nDev", company="Acme\nAcme"
    )
    s.add_all([j, _job(2)])
    s.commit()
    assert repair_duplicated_text(s, apply=False) == {"repaired": 1}
    assert j.title == "Dev\nDev"
    assert repair_duplicated_text(s, apply=True) == {"repaired": 1}
    assert (j.title, j.company, j.location) == ("Dev", "Acme", "Austin, TX")
    assert j.dedupe_key == "acme|dev|austin tx"
    assert repair_duplicated_text(s, apply=True) == {"repaired": 0}


def test_cli_dry_run_and_apply(env, monkeypatch):
    s, settings, tmp_path = env
    s.add(_job(1))
    s.commit()
    prof = tmp_path / "me.yaml"
    prof.write_text(
        "name: me\nsearch:\n  country: United States\n  experience_level: senior\n"
    )
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    monkeypatch.setattr(main_mod, "init_db", lambda st: None)
    monkeypatch.setattr(main_mod, "get_session", lambda st: get_session(settings))
    runner = CliRunner()

    res = runner.invoke(main_mod.cli, ["reapply-filters", "-p", str(prof), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "would skip 1" in res.output
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.MATCHED

    res = runner.invoke(main_mod.cli, ["reapply-filters", "-p", str(prof)])
    assert "skipped 1" in res.output
    s.expire_all()
    assert s.query(Job).one().status == JobStatus.SKIPPED


def test_other_profiles_jobs_untouched(env):
    s, _, _ = env
    mine = _job(1, profile_name="me")
    other = _job(2, profile_name="other")
    s.add_all([mine, other])
    s.commit()
    prof = {**PROFILE, "name": "me"}
    assert (
        reapply_filters(s, prof, DiscoveryConfig(), profile_id="me", apply=True)[
            "skipped"
        ]
        == 1
    )
    assert mine.status == JobStatus.SKIPPED
    assert other.status == JobStatus.MATCHED


def test_startup_backfill_recomputes_stale_legacy_keys(env):
    from job_agent.db.session import _backfill_dedupe_keys, get_engine
    from job_agent.utils.job_text import dedupe_key

    s, settings, _ = env
    j = _job(1, title="Backend Dev\nBackend Dev", company="Acme", location="Austin")
    j.dedupe_key = "acme|backend dev backend dev|austin"
    s.add(j)
    s.commit()
    _backfill_dedupe_keys(get_engine(settings))
    s.expire_all()
    assert s.get(Job, j.id).dedupe_key == dedupe_key("Backend Dev", "Acme", "Austin")


def test_repair_resyncs_stale_keys_on_clean_rows(env):
    s, _, _ = env
    j = _job(2, title="Backend Dev", company="Acme", location="Austin")
    j.dedupe_key = "stale"
    s.add(j)
    s.commit()
    repair_duplicated_text(s, apply=True)
    s.expire_all()
    assert s.get(Job, j.id).dedupe_key == "acme|backend dev|austin"


CA_PROFILE = {"name": "me", "search": {"country": "Canada"}}


def test_dry_run_uses_normalized_text(env):
    s, _, _ = env
    s.add(_job(1, location="United\nStates"))
    s.commit()
    dry = reapply_filters(
        s, CA_PROFILE, DiscoveryConfig(), profile_id="me", apply=False
    )
    assert dry["skipped"] == 1
    assert s.query(Job).one().location == "United\nStates"
    repair_duplicated_text(s, apply=True)
    assert (
        reapply_filters(s, CA_PROFILE, DiscoveryConfig(), profile_id="me", apply=True)[
            "skipped"
        ]
        == 1
    )


def test_stale_derived_region_is_refreshed(env):
    s, _, _ = env
    stale = _job(1, location="Remote excluding US", region="US")
    explicit = _job(2, location="Remote", region="US")  # platform-supplied
    s.add_all([stale, explicit])
    s.commit()
    out = reapply_filters(s, CA_PROFILE, DiscoveryConfig(), profile_id="me", apply=True)
    assert out["skipped"] == 1
    assert stale.status == JobStatus.MATCHED
    assert explicit.status == JobStatus.SKIPPED


def test_bookmark_after_selection_is_not_skipped(env, monkeypatch):
    from sqlalchemy import update

    import job_agent.orchestrator.pipeline_steps as ps

    s, _, _ = env
    j = _job(1)
    s.add(j)
    s.commit()
    import job_agent.orchestrator.prefilter as pf

    real = pf.prefilter_posting

    def racing(posting, profile, cfg):
        s.execute(update(Job).where(Job.id == j.id).values(bookmarked=True))
        return real(posting, profile, cfg)

    monkeypatch.setattr(pf, "prefilter_posting", racing)
    out = ps.reapply_filters(s, PROFILE, DiscoveryConfig(), profile_id="me", apply=True)
    assert out["skipped"] == 0
    s.expire_all()
    assert j.status == JobStatus.MATCHED and j.bookmarked


def test_cli_dry_run_does_not_backfill(env, monkeypatch):
    s, settings, tmp_path = env
    j = _job(1, title="Dev\nDev", location="Austin, TX")
    s.add(j)
    s.commit()
    j.dedupe_key = "stale-key"
    s.commit()
    prof = tmp_path / "me.yaml"
    prof.write_text("name: me\nsearch:\n  country: United States\n")
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    monkeypatch.setattr(main_mod, "get_session", lambda st: get_session(settings))
    res = CliRunner().invoke(
        main_mod.cli, ["reapply-filters", "-p", str(prof), "--dry-run"]
    )
    assert res.exit_code == 0, res.output
    s.expire_all()
    assert s.query(Job).one().dedupe_key == "stale-key"


def test_cli_dry_run_does_not_migrate_old_schema(env, monkeypatch):
    import sqlalchemy

    from job_agent.db.session import get_engine

    s, settings, tmp_path = env
    s.close()
    with get_engine(settings).begin() as conn:
        conn.execute(sqlalchemy.text("DROP INDEX IF EXISTS ix_jobs_dedupe_key"))
        conn.execute(sqlalchemy.text("ALTER TABLE jobs DROP COLUMN dedupe_key"))
    prof = tmp_path / "me.yaml"
    prof.write_text("name: me\nsearch:\n  country: United States\n")
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    res = CliRunner().invoke(
        main_mod.cli, ["reapply-filters", "-p", str(prof), "--dry-run"]
    )
    assert res.exit_code != 0
    assert "needs migration" in res.output
    cols = [
        c["name"] for c in sqlalchemy.inspect(get_engine(settings)).get_columns("jobs")
    ]
    assert "dedupe_key" not in cols


def test_cli_dry_run_does_not_create_missing_db(tmp_path, monkeypatch):
    reset_engine()
    db = tmp_path / "missing.db"
    settings = Settings(
        _env_file=None, database_url=f"sqlite:///{db}", flask_secret_key="t"
    )
    prof = tmp_path / "me.yaml"
    prof.write_text("name: me\nsearch:\n  country: United States\n")
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    res = CliRunner().invoke(
        main_mod.cli, ["reapply-filters", "-p", str(prof), "--dry-run"]
    )
    reset_engine()
    assert res.exit_code != 0
    assert not db.exists()
