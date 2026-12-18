"""Profiles are identified by file stem, not by the YAML display name."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

import job_agent.main as main_mod
from job_agent.config import DiscoveryConfig, Settings, profile_id_from_path
from job_agent.dashboard.app import create_app
from job_agent.dashboard.routes import actions
from job_agent.db.models import Job, JobStatus, Platform
from job_agent.db.profile_ids import migrate_profile_names
from job_agent.db.repository import JobRepository
from job_agent.db.session import get_session, init_db, reset_engine
from job_agent.orchestrator import pipeline
from job_agent.orchestrator.pipeline_steps import reapply_filters

US = {"search": {"country": "United States"}}


@pytest.fixture
def db(tmp_path):
    reset_engine()
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key",
        database_url=f"sqlite:///{tmp_path / 'p.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    s = get_session(settings)
    yield s, settings, tmp_path
    s.close()
    reset_engine()


def _job(i, owner, status=JobStatus.MATCHED, plat=Platform.LINKEDIN, loc="Indore"):
    return Job(
        external_id=f"j{i}",
        platform=plat,
        title="Backend Engineer",
        company=f"Co{i}",
        location=f"{loc}, India",
        status=status,
        profile_name=owner,
    )


def _profiles(d, **files):
    d.mkdir(exist_ok=True)
    for stem, body in files.items():
        (d / f"{stem}.yaml").write_text(body)
    return d


def test_profile_id_is_file_stem():
    assert profile_id_from_path("config/profiles/williams.yaml") == "williams"


def test_identical_display_names_do_not_affect_each_other(db):
    s, _, _ = db
    a, b = _job(1, "alice"), _job(2, "bob")
    s.add_all([a, b])
    s.commit()
    # Both profile files share the display name "Dev"; only the id decides.
    prof = {"name": "Dev", **US}
    out = reapply_filters(s, prof, DiscoveryConfig(), profile_id="alice", apply=True)
    assert out["skipped"] == 1
    s.expire_all()
    assert a.status == JobStatus.SKIPPED
    assert b.status == JobStatus.MATCHED


def test_display_name_rename_does_not_orphan_rows(db):
    s, _, _ = db
    j = _job(1, "alice")
    s.add(j)
    s.commit()
    renamed = {"name": "Totally New Name", **US}
    out = reapply_filters(s, renamed, DiscoveryConfig(), profile_id="alice", apply=True)
    assert out["checked"] == 1 and out["skipped"] == 1


def test_run_stamps_file_id_not_display_name(db, monkeypatch):
    s, settings, _ = db
    monkeypatch.setattr(
        pipeline, "load_profile", lambda p: {"name": "Display Name", "search": {}}
    )
    captured = {}
    for n in ("AIClient", "JobMatcher", "ResumeTailor", "CoverLetterGenerator"):
        monkeypatch.setattr(pipeline, n, lambda *a, **k: object())

    def fake_refilter(session, profile, cfg, **kw):
        captured.update(kw)
        return {"checked": 0, "skipped": 0}

    monkeypatch.setattr(pipeline, "reapply_filters", fake_refilter)
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    pipeline.run_pipeline(settings, "config/profiles/alice.yaml", "linkedin")
    assert captured["profile_id"] == "alice"


def _dash_env(tmp_path, monkeypatch, profile_files):
    reset_engine()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'd.db'}",
        flask_secret_key="t",
    )
    init_db(settings)
    profiles = _profiles(tmp_path / "profiles", **profile_files)
    monkeypatch.setattr(actions, "PROFILES_DIR", profiles)
    app = create_app(settings)
    app.config["TESTING"] = True
    return app, settings, profiles


def test_blank_owner_approve_is_assigned_and_picked_up(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: Dev\n", "bob": "name: Dev\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        assert c.post(f"/feed/{jid}/apply").status_code == 200
    s = get_session(settings)
    try:
        job = s.get(Job, jid)
        assert job.status == JobStatus.APPROVED
        assert job.profile_name == "alice.yaml".removesuffix(".yaml")
        got = JobRepository(s).list_by_status(
            JobStatus.APPROVED,
            platforms=[Platform.LINKEDIN],
            profile_name="alice",
        )
        assert [j.id for j in got] == [jid]
    finally:
        s.close()
        reset_engine()


def test_approve_keeps_existing_owner(tmp_path, monkeypatch):
    app, settings, _ = _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n"})
    s = get_session(settings)
    s.add(_job(1, "bob", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        c.post(f"/feed/{jid}/apply")
    s = get_session(settings)
    try:
        assert s.get(Job, jid).profile_name == "bob"
    finally:
        s.close()
        reset_engine()


def test_apply_approved_adopts_blank_and_unknown_owners_only(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n", bob="name: Dev\n")
    s.add_all(
        [
            _job(1, "alice", JobStatus.APPROVED),
            _job(2, "", JobStatus.APPROVED),
            _job(3, "Old Display Name", JobStatus.APPROVED),
            _job(4, "bob", JobStatus.APPROVED),
            _job(5, "Dev", JobStatus.APPROVED),  # legacy name of other profiles
        ]
    )
    s.commit()
    monkeypatch.setattr(pipeline, "AIClient", lambda *a, **k: object())
    monkeypatch.setattr(pipeline, "ResumeTailor", lambda *a, **k: object())
    monkeypatch.setattr(pipeline, "CoverLetterGenerator", lambda *a, **k: object())
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert stats["adopted"] == 2
    s.expire_all()
    owners = {j.external_id: j.profile_name for j in s.query(Job)}
    assert owners == {
        "j1": "alice",
        "j2": "alice",
        "j3": "alice",
        "j4": "bob",
        "j5": "Dev",
    }


def test_migration_unique_ambiguous_unknown(db):
    s, _, tmp_path = db
    profiles = _profiles(
        tmp_path / "pr",
        williams="name: Williams Dev\n",
        c1="name: Copy\n",
        c2="name: Copy\n",
        nameless="search: {}\n",
    )
    s.add_all(
        [
            _job(1, "Williams Dev"),
            _job(2, "Williams Dev"),
            _job(3, "Copy"),
            _job(4, "Ghost"),
            _job(5, "williams"),  # already an id
            _job(6, ""),
        ]
    )
    s.commit()
    dry = migrate_profile_names(s, profiles, apply=False)
    assert dry["mapped"] == {"Williams Dev": ("williams", 2)}
    assert dry["ambiguous"] == {"Copy": (["c1", "c2"], 1)}
    assert dry["unknown"] == {"Ghost": 1}
    assert dry["rows_mapped"] == 2
    assert s.query(Job).filter_by(profile_name="Williams Dev").count() == 2

    migrate_profile_names(s, profiles, apply=True)
    owners = sorted(j.profile_name for j in s.query(Job))
    assert owners == ["", "Copy", "Ghost", "williams", "williams", "williams"]
    # idempotent
    assert migrate_profile_names(s, profiles, apply=True)["rows_mapped"] == 0


def test_migration_cli_dry_run_and_apply(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", williams="name: Williams Dev\n")
    s.add(_job(1, "Williams Dev"))
    s.commit()
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    runner = CliRunner()
    args = ["migrate-profile-names", "--profiles-dir", str(profiles)]
    res = runner.invoke(main_mod.cli, [*args, "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "Would map 1 job(s)" in res.output
    s.expire_all()
    assert s.query(Job).one().profile_name == "Williams Dev"
    res = runner.invoke(main_mod.cli, args)
    assert res.exit_code == 0, res.output
    s.expire_all()
    assert s.query(Job).one().profile_name == "williams"


def test_claimable_by_in_single_profile_directory(db):
    s, _, _ = db
    s.add_all([_job(1, "", JobStatus.APPROVED), _job(2, "Old", JobStatus.APPROVED)])
    s.commit()
    got = JobRepository(s).list_by_status(
        JobStatus.APPROVED, claimable_by=("alice", set())
    )
    assert len(got) == 2
