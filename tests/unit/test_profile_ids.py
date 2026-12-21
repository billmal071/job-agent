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


def _patch_apply_env(monkeypatch, *, login_error=None, apply_error=None, creds=True):
    """Fake the browser/driver/apply layers of apply_approved; return a call log."""
    import contextlib

    calls = []

    class Cred:
        username = "u"
        encrypted_password = "p"

    class Driver:
        def login(self, user, pw):
            if login_error:
                raise login_error

        def close(self):
            pass

    @contextlib.contextmanager
    def fake_browser(plat, settings):
        yield object()

    def fake_apply(job, **kw):
        calls.append(job.external_id)
        if apply_error:
            raise apply_error
        return True

    monkeypatch.setattr(pipeline, "AIClient", lambda *a, **k: object())
    monkeypatch.setattr(pipeline, "ResumeTailor", lambda *a, **k: object())
    monkeypatch.setattr(pipeline, "CoverLetterGenerator", lambda *a, **k: object())
    monkeypatch.setattr(pipeline, "_open_browser", fake_browser)
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: Driver())
    monkeypatch.setattr(pipeline, "apply_to_job", fake_apply)
    monkeypatch.setattr(pipeline, "decrypt", lambda x: "pw")
    monkeypatch.setattr(pipeline, "generate_cold_email_draft", lambda **k: None)
    monkeypatch.setattr(
        pipeline.CredentialRepository,
        "get",
        lambda self, plat: Cred() if creds else None,
    )
    return calls


def _approved_set(s):
    s.add_all(
        [
            _job(1, "alice", JobStatus.APPROVED),
            _job(2, "", JobStatus.APPROVED),
            _job(3, "Old Display Name", JobStatus.APPROVED),
            _job(4, "bob", JobStatus.APPROVED),
        ]
    )
    s.commit()


def _owners(s):
    s.expire_all()
    return {j.external_id: j.profile_name for j in s.query(Job)}


def test_apply_approved_adopts_blank_only_and_reports_other_profiles(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")  # bob is not here
    _approved_set(s)
    calls = _patch_apply_env(monkeypatch)
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert sorted(calls) == ["j1", "j2"]
    assert stats["adopted"] == 1
    assert stats["other_profiles"] == 2  # bob and the unrecognised owner
    assert _owners(s) == {
        "j1": "alice",
        "j2": "alice",
        "j3": "Old Display Name",
        "j4": "bob",
    }


def test_apply_approved_does_not_claim_without_credentials(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    _approved_set(s)
    calls = _patch_apply_env(monkeypatch, creds=False)
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert calls == [] and stats["adopted"] == 0
    assert _owners(s)["j2"] == ""


def test_apply_approved_does_not_claim_when_login_fails(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    _approved_set(s)
    calls = _patch_apply_env(monkeypatch, login_error=RuntimeError("login"))
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert calls == [] and stats["adopted"] == 0
    assert _owners(s)["j2"] == ""


def test_apply_approved_claim_rolls_back_when_attempt_raises(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    _approved_set(s)
    _patch_apply_env(monkeypatch, apply_error=RuntimeError("boom"))
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert stats["adopted"] == 0 and stats["failed"] == 2
    assert _owners(s)["j2"] == ""


def test_claim_for_apply_requires_unchanged_approval(db):
    s, _, _ = db
    s.add_all(
        [
            _job(1, "", JobStatus.APPROVED),
            _job(2, "", JobStatus.MATCHED),  # approval undone
            _job(3, "bob", JobStatus.APPROVED),
            _job(4, "alice", JobStatus.APPROVED),
        ]
    )
    s.commit()
    rows = {j.external_id: j for j in s.query(Job)}
    repo = JobRepository(s)
    at = {k: (j.id, j.profile_name or "", j.updated_at) for k, j in rows.items()}
    assert repo.claim_for_apply(at["j1"][0], "alice", "", at["j1"][2]) is True
    assert repo.claim_for_apply(at["j2"][0], "alice", "", at["j2"][2]) is False
    # owner changed since load (re-approved under bob): stale worker refused
    assert repo.claim_for_apply(at["j3"][0], "alice", "", at["j3"][2]) is False
    # already owned by the worker's profile: ok only while unchanged
    assert repo.claim_for_apply(at["j4"][0], "alice", "alice", at["j4"][2]) is True
    s.commit()
    # a second claim from the same captured timestamp is rejected: even a
    # same-owner claim advances updated_at
    assert repo.claim_for_apply(at["j4"][0], "alice", "alice", at["j4"][2]) is False
    stale = at["j4"][2].replace(year=2001)
    assert repo.claim_for_apply(at["j4"][0], "alice", "alice", stale) is False
    assert _owners(s) == {"j1": "alice", "j2": "", "j3": "bob", "j4": "alice"}


def test_apply_approved_skips_job_changed_after_login(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    s.add_all([_job(1, "alice", JobStatus.APPROVED), _job(2, "", JobStatus.APPROVED)])
    s.commit()
    calls = _patch_apply_env(monkeypatch)

    class Driver:
        def login(self, user, pw):
            # While logging in, j1 is undone and j2 re-approved under bob.
            other = get_session(settings)
            try:
                j1 = other.query(Job).filter_by(external_id="j1").one()
                j1.status = JobStatus.MATCHED
                j2 = other.query(Job).filter_by(external_id="j2").one()
                j2.profile_name = "bob"
                other.commit()
            finally:
                other.close()

        def close(self):
            pass

    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: Driver())
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert calls == [] and stats["skipped"] == 2 and stats["adopted"] == 0
    assert _owners(s) == {"j1": "alice", "j2": "bob"}


def test_migration_matches_untrimmed_legacy_display_name(db):
    s, _, tmp_path = db
    profiles = _profiles(tmp_path / "pr", bob='name: " Bob "\n')
    s.add(_job(1, " Bob "))
    s.commit()
    out = migrate_profile_names(s, profiles, apply=True)
    assert out["mapped"] == {" Bob ": ("bob", 1)}
    assert out["unknown"] == {}
    assert _owners(s) == {"j1": "bob"}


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


def _approve_blank(tmp_path, monkeypatch, form):
    app, settings, _ = _dash_env(
        tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"}
    )
    s = get_session(settings)
    s.add(_job(1, "", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        assert c.post(f"/feed/{jid}/apply", data=form).status_code == 200
    s = get_session(settings)
    try:
        return s.get(Job, jid).profile_name
    finally:
        s.close()
        reset_engine()


def test_blank_owner_approve_uses_selected_profile(tmp_path, monkeypatch):
    # alice is the default (alphabetical); the page has bob selected.
    assert _approve_blank(tmp_path, monkeypatch, {"profile": "bob.yaml"}) == "bob"


@pytest.mark.parametrize("form", [{"profile": "nope.yaml"}, {"profile": ""}, {}])
def test_blank_owner_approve_falls_back_to_default(tmp_path, monkeypatch, form):
    assert _approve_blank(tmp_path, monkeypatch, form) == "alice"


def test_approve_buttons_send_the_selected_profile(tmp_path, monkeypatch):
    from pathlib import Path

    tpl = Path(__file__).parents[2] / "src/job_agent/dashboard/templates/feed"
    for name in ("_card.html", "_panel.html"):
        text = (tpl / name).read_text()
        assert 'hx-post="/feed/{{ job.id }}/apply" hx-include="#run-profile"' in text


def test_apply_approved_status_reports_other_profiles():
    html = actions._render_status(
        {
            "task_id": "t",
            "name": "Apply Approved",
            "status": "completed",
            "result": {
                "applied": 1,
                "failed": 0,
                "skipped": 0,
                "adopted": 1,
                "other_profiles": 2,
            },
        }
    )
    assert "2 approved jobs belong to other profiles" in html
    assert "other_profiles" not in html


def test_migration_reports_id_that_is_also_another_display_name(db):
    s, _, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alex="name: Alex\n", jane="name: alex\n")
    s.add(_job(1, "alex"))
    s.commit()
    out = migrate_profile_names(s, profiles, apply=True)
    assert out["collisions"] == {"alex": ("alex", ["jane"], 1)}
    assert out["rows_mapped"] == 0
    assert _owners(s) == {"j1": "alex"}


def test_south_africa_with_nbsp_is_not_the_continent():
    from job_agent.utils.job_text import _has_region_signal

    assert not _has_region_signal("cape town, south\u00a0africa")
    assert _has_region_signal("remote, africa")


def test_manual_login_wait_uses_elapsed_deadline():
    import inspect

    from job_agent.browser import auth

    assert "time.monotonic()" in inspect.getsource(auth)


def test_claim_blank_owner_only_fills_blank():
    j = _job(1, "")
    pipeline._claim_blank_owner(j, "alice")
    assert j.profile_name == "alice"
    pipeline._claim_blank_owner(j, "bob")
    assert j.profile_name == "alice"
    j2 = _job(2, None)
    pipeline._claim_blank_owner(j2, "alice")
    assert j2.profile_name == "alice"


def _snapshot(s):
    s.expire_all()
    return sorted(
        (j.external_id, j.status.value, j.profile_name, j.title, j.dedupe_key)
        for j in s.query(Job)
    )


def _stale_jobs(s):
    # Out-of-region job a refilter would SKIP, plus duplicated text a repair fixes.
    j = _job(1, "alice")
    j.title = "Backend Engineer\nBackend Engineer"
    s.add_all([j, _job(2, "alice")])
    s.commit()


@pytest.mark.parametrize(
    "kwargs, agent_dry",
    [({"discover_only": True}, False), ({}, True)],
)
def test_run_startup_sweeps_do_not_write_when_read_only(
    db, monkeypatch, kwargs, agent_dry
):
    s, settings, tmp_path = db
    profiles = _profiles(
        tmp_path / "pr", alice="name: A\nsearch:\n  country: United States\n"
    )
    _stale_jobs(s)
    settings.agent.dry_run = agent_dry
    before = _snapshot(s)
    for n in ("AIClient", "JobMatcher", "ResumeTailor", "CoverLetterGenerator"):
        monkeypatch.setattr(pipeline, n, lambda *a, **k: object())
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    pipeline.run_pipeline(settings, str(profiles / "alice.yaml"), "linkedin", **kwargs)
    assert _snapshot(s) == before


def test_normal_run_still_refilters(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(
        tmp_path / "pr", alice="name: A\nsearch:\n  country: United States\n"
    )
    _stale_jobs(s)
    for n in ("AIClient", "JobMatcher", "ResumeTailor", "CoverLetterGenerator"):
        monkeypatch.setattr(pipeline, n, lambda *a, **k: object())
    monkeypatch.setattr(
        pipeline, "_open_browser", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    pipeline.run_pipeline(settings, str(profiles / "alice.yaml"), "linkedin")
    s.expire_all()
    # Both seeded jobs are refiltered (separately from the title repair).
    assert {j.status for j in s.query(Job)} == {JobStatus.SKIPPED}
    assert s.query(Job).filter_by(external_id="j1").one().title == ("Backend Engineer")


def test_cli_dry_runs_change_nothing(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(
        tmp_path / "pr", alice="name: Old Name\nsearch:\n  country: United States\n"
    )
    _stale_jobs(s)
    s.add(_job(3, "Old Name"))
    s.commit()
    before = _snapshot(s)
    monkeypatch.setattr(main_mod, "load_settings", lambda c=None: settings)
    runner = CliRunner()
    for args in (
        ["reapply-filters", "-p", str(profiles / "alice.yaml"), "--dry-run"],
        [
            "reapply-filters",
            "-p",
            str(profiles / "alice.yaml"),
            "--dry-run",
            "--include-unassigned",
        ],
        ["migrate-profile-names", "--profiles-dir", str(profiles), "--dry-run"],
        ["requeue-match-errors"],
    ):
        res = runner.invoke(main_mod.cli, args)
        assert res.exit_code == 0, (args, res.output)
        assert _snapshot(s) == before, args


def test_safe_url_drops_query_and_fragment():
    from job_agent.utils.logging import safe_url

    u = "https://user:pw@www.linkedin.com/checkpoint/challenge?token=SECRET#frag-SECRET"
    out = safe_url(u)
    assert out == "https://www.linkedin.com/checkpoint/challenge"
    assert "SECRET" not in out and "pw" not in out


def test_login_failure_message_and_logs_never_leak_url_secrets():
    from unittest.mock import MagicMock, patch

    from structlog.testing import capture_logs

    from job_agent.browser.auth import AuthManager

    url = "https://www.linkedin.com/checkpoint/challenge?token=SECRET#frag"
    page = MagicMock()
    type(page).url = property(lambda self: url)
    page.locator.return_value.count.return_value = 0
    ctx = MagicMock()
    ctx.new_page.return_value = page
    auth = AuthManager(ctx)
    with (
        patch.object(auth, "is_logged_in", return_value=False),
        patch("job_agent.browser.auth.human_delay"),
        patch("job_agent.browser.auth.human_click"),
        patch("job_agent.browser.auth.human_type"),
        patch("job_agent.browser.auth.time") as t,
        capture_logs() as logs,
    ):
        t.monotonic.side_effect = [0, 1000, 2000, 3000]
        with pytest.raises(RuntimeError) as exc:
            auth._login_linkedin("u", "p")
    assert "SECRET" not in str(exc.value) and "frag" not in str(exc.value)
    assert "SECRET" not in repr(logs)


def test_claim_blank_owner_never_on_read_only_runs():
    j = _job(1, "")
    pipeline._claim_blank_owner(j, "alice", read_only=True)
    assert j.profile_name == ""
    pipeline._claim_blank_owner(j, "alice")
    assert j.profile_name == "alice"


def test_cdp_url_is_not_in_errors_or_logs(monkeypatch):
    from unittest.mock import MagicMock

    from structlog.testing import capture_logs

    from job_agent.browser import manager as mgr

    secret = "http://operator:tok3n@chrome.internal:9222/devtools?key=SECRET"
    pw = MagicMock()
    pw.chromium.connect_over_cdp.side_effect = RuntimeError(secret)
    monkeypatch.setattr(mgr, "sync_playwright", lambda: MagicMock(start=lambda: pw))
    settings = MagicMock()
    settings.browser.cdp_url = secret
    bm = mgr.BrowserManager.__new__(mgr.BrowserManager)
    bm.settings = settings
    with capture_logs() as logs, pytest.raises(RuntimeError) as exc:
        bm._start_cdp()
    assert "chrome.internal" not in str(exc.value) and "SECRET" not in str(exc.value)
    pw2 = MagicMock()
    monkeypatch.setattr(mgr, "sync_playwright", lambda: MagicMock(start=lambda: pw2))
    with capture_logs() as logs2:
        bm._start_cdp()
    assert "chrome.internal" not in repr(logs + logs2)


def test_migration_name_shared_with_unseen_profile_is_ambiguous(db):
    s, _, tmp_path = db
    seen = _profiles(tmp_path / "pr", alice="name: Dev\n")
    other = _profiles(tmp_path / "cli", bob="name: Dev\n")  # outside scanned dir
    s.add(_job(1, "Dev"))
    s.commit()
    # Without knowing about bob the name would map to alice; with it, ambiguous.
    out = migrate_profile_names(s, seen, apply=True, extra_dirs=[other])
    assert out["mapped"] == {} and "Dev" in out["ambiguous"]
    assert _owners(s) == {"j1": "Dev"}


def test_recorded_profile_dirs_finds_cli_profiles(db):
    from job_agent.db.models import AgentRun
    from job_agent.db.profile_ids import recorded_profile_dirs

    s, _, tmp_path = db
    other = _profiles(tmp_path / "cli", bob="name: Dev\n")
    s.add_all(
        [
            AgentRun(profile_name=str(other / "bob.yaml")),
            AgentRun(profile_name=str(tmp_path / "gone" / "x.yaml")),
            AgentRun(profile_name="alice.yaml"),
        ]
    )
    s.commit()
    dirs, missing = recorded_profile_dirs(s)
    assert dirs == [other.resolve()]
    assert missing == [str(tmp_path / "gone" / "x.yaml")]


def _two_profile_env(tmp_path, monkeypatch):
    return _dash_env(tmp_path, monkeypatch, {"alice": "name: A\n", "bob": "name: B\n"})


def test_apply_count_is_scoped_to_the_selected_profile(tmp_path, monkeypatch):
    app, settings, _ = _two_profile_env(tmp_path, monkeypatch)
    s = get_session(settings)
    s.add_all(
        [
            _job(1, "alice", JobStatus.APPROVED),
            _job(2, "", JobStatus.APPROVED),
            _job(3, "bob", JobStatus.APPROVED),
            _job(4, "bob", JobStatus.APPROVED),
        ]
    )
    s.commit()
    s.close()
    with app.test_client() as c:
        # default profile is alice: own + unowned only
        assert "Apply approved (2)" in c.get("/feed/approved-action").data.decode()
        assert (
            "Apply approved (3)"
            in c.get("/feed/approved-action?profile=bob.yaml").data.decode()
        )
        assert "Apply approved (2)" in c.get("/").data.decode()
    reset_engine()


def test_undo_returns_ownership_with_the_status(tmp_path, monkeypatch):
    import json

    app, settings, _ = _two_profile_env(tmp_path, monkeypatch)
    s = get_session(settings)
    s.add(_job(1, "", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"})
        undo = json.loads(r.headers["HX-Trigger"])["toast"]["undo"]
        assert undo["clear_owner"] and undo["clear_owner"] != "bob"
        form = {
            "status": undo["status"],
            "from": undo["from"],
            "token": undo["token"],
            "clear_owner": undo["clear_owner"],
        }
        assert c.post(undo["url"], data=form).status_code == 200
    s = get_session(settings)
    try:
        j = s.get(Job, jid)
        assert j.status == JobStatus.QUEUED and j.profile_name == ""
    finally:
        s.close()
        reset_engine()


def test_apply_approved_names_task_for_selected_profile_and_warns_on_other(
    tmp_path, monkeypatch
):
    from unittest.mock import patch

    app, _, _ = _two_profile_env(tmp_path, monkeypatch)
    with app.test_client() as c, patch.object(actions, "task_runner") as runner:
        runner.run_exclusive.return_value = ("t1", True)
        c.post("/actions/apply-approved", data={"profile": "bob.yaml"})
        assert runner.run_exclusive.call_args.args[0] == "Apply Approved (bob)"
        # Another profile's run holds the slot: no polling of its task.
        runner.run_exclusive.return_value = ("t0", False)
        runner.get_status.return_value = {"name": "Apply Approved (alice)"}
        html = c.post(
            "/actions/apply-approved", data={"profile": "bob.yaml"}
        ).data.decode()
        assert "nothing was started for bob" in html and "every 2s" not in html
        # Same profile already running: keep polling it.
        runner.get_status.return_value = {"name": "Apply Approved (bob)"}
        html = c.post(
            "/actions/apply-approved", data={"profile": "bob.yaml"}
        ).data.decode()
        assert "/actions/status/t0" in html
    reset_engine()


def test_run_exclusive_group_blocks_other_names():
    import threading

    from job_agent.dashboard.tasks import TaskRunner

    runner = TaskRunner()
    gate = threading.Event()
    a, ok1 = runner.run_exclusive("X (a)", gate.wait, exclusive_group="g")
    b, ok2 = runner.run_exclusive("X (b)", gate.wait, exclusive_group="g")
    try:
        assert ok1 and not ok2 and a == b
    finally:
        gate.set()


def test_migration_external_only_name_is_left_alone_not_labelled(db):
    s, _, tmp_path = db
    seen = _profiles(tmp_path / "pr", carol="name: Carol\n")
    other = _profiles(tmp_path / "cli", alice="name: Alice\n")
    s.add(_job(1, "Alice"))
    s.commit()
    out = migrate_profile_names(s, seen, apply=True, extra_dirs=[other])
    assert out["mapped"] == {} and out["unknown"] == {"Alice": 1}
    assert _owners(s) == {"j1": "Alice"}  # never "alice (/dir)"


def test_not_in_office_is_not_an_exclusion_and_outside_us_stays_remote():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("Remote, not in-office, US only")[1] == ["US"]
    assert classify_remote("Europe, not in US")[1] == ["Europe"]
    assert classify_remote("Outside US", remote_board=True)[0] is True
    assert classify_remote("Luxor, Egypt", remote_board=True)[0] is False
    assert classify_remote("(Outside US)", remote_board=True)[0] is True
    assert classify_remote("Outside South Africa", remote_board=True)[0] is True
    assert classify_remote("Boston (except downtown)", remote_board=True)[0] is False
    assert classify_remote("South Africa", remote_board=True)[0] is False


def test_undo_never_releases_a_preexisting_owner(tmp_path, monkeypatch):
    import json

    app, settings, _ = _two_profile_env(tmp_path, monkeypatch)
    s = get_session(settings)
    s.add(_job(1, "bob", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply")
        undo = json.loads(r.headers["HX-Trigger"])["toast"]["undo"]
        assert "clear_owner" not in undo  # the approval assigned nothing
        form = {
            "status": undo["status"],
            "from": undo["from"],
            "token": undo["token"],
            "clear_owner": "bob",  # forged / unsigned
        }
        # A marker that does not verify is refused, never half-applied.
        assert c.post(undo["url"], data=form).status_code == 409
        form["clear_owner"] = ""  # no marker: plain status undo
        assert c.post(undo["url"], data=form).status_code == 200
    s = get_session(settings)
    try:
        assert s.get(Job, jid).profile_name == "bob"
    finally:
        s.close()
        reset_engine()


def test_migration_symlinked_profile_keeps_its_own_id(db):
    s, _, tmp_path = db
    seen = _profiles(tmp_path / "pr", alice="name: Dev\n")
    other = tmp_path / "cli"
    other.mkdir()
    (other / "bob.yaml").symlink_to(seen / "alice.yaml")
    s.add(_job(1, "Dev"))
    s.commit()
    out = migrate_profile_names(s, seen, apply=True, extra_dirs=[other])
    assert out["mapped"] == {} and "Dev" in out["ambiguous"]
    assert _owners(s) == {"j1": "Dev"}


def test_migration_reserves_ids_from_extra_dirs(db):
    s, _, tmp_path = db
    seen = _profiles(tmp_path / "pr", alice="name: bob\n")
    other = _profiles(tmp_path / "cli", bob="name: Bob\n")
    s.add(_job(1, "bob"))  # already bob's id (external profile)
    s.commit()
    out = migrate_profile_names(s, seen, apply=True, extra_dirs=[other])
    assert out["mapped"] == {} and "bob" in out["collisions"]
    assert _owners(s) == {"j1": "bob"}


def test_overview_selector_and_count_use_the_same_profile(tmp_path, monkeypatch):
    app, settings, _ = _two_profile_env(tmp_path, monkeypatch)
    s = get_session(settings)
    s.add_all([_job(1, "alice", JobStatus.APPROVED)])
    s.commit()
    s.close()
    with app.test_client() as c:
        html = c.get("/overview").data.decode()
        assert '<option value="alice.yaml" selected>' in html
        assert "Start applying to 1 approved job now?" in html
        assert c.get("/feed/approved-count?profile=bob.yaml").get_json() == {"count": 0}
        assert c.get("/feed/approved-count?profile=alice.yaml").get_json() == {
            "count": 1
        }
    reset_engine()


def test_hyphen_guard_only_covers_workplace_phrases():
    assert detect_regions_for("Remote (outside-US)") == []
    assert detect_regions_for("Remote, not in-office, US only") == ["US"]


def detect_regions_for(text):
    from job_agent.utils.job_text import detect_regions

    return detect_regions(text)


def test_failed_run_status_marks_terminal_for_feed_refresh():
    html = actions._render_status(
        {
            "task_id": "t",
            "name": "Run Pipeline",
            "status": "failed",
            "error": "boom",
        }
    )
    assert 'data-terminal="1"' in html
    from pathlib import Path

    js = (
        Path(__file__).parents[2] / "src/job_agent/dashboard/static/js/app.js"
    ).read_text()
    assert "dataset.terminal" in js


def test_camoufox_launch_failure_stops_the_driver(monkeypatch):
    from unittest.mock import MagicMock

    from job_agent.browser import manager as mgr

    ctx = MagicMock()
    ctx.__enter__.side_effect = RuntimeError("launch failed")
    monkeypatch.setattr(mgr, "Camoufox", lambda **k: ctx, raising=False)
    import sys
    import types

    fake = types.ModuleType("camoufox.sync_api")
    fake.Camoufox = lambda **k: ctx
    monkeypatch.setitem(sys.modules, "camoufox", types.ModuleType("camoufox"))
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", fake)
    bm = mgr.BrowserManager.__new__(mgr.BrowserManager)
    bm.settings = MagicMock()
    bm.settings.browser.proxy = ""
    with pytest.raises(RuntimeError, match="launch failed"):
        bm._start_camoufox()
    ctx.__exit__.assert_called_once()


def test_overview_count_script_ignores_superseded_responses():
    from pathlib import Path

    js = (
        Path(__file__).parents[2] / "src/job_agent/dashboard/static/js/app.js"
    ).read_text()
    assert "mine !== seq" in js and "btn.disabled = true" in js


def test_undo_with_unverifiable_marker_fails_and_changes_nothing(tmp_path, monkeypatch):
    import json

    app, settings, _ = _two_profile_env(tmp_path, monkeypatch)
    s = get_session(settings)
    s.add(_job(1, "", status=JobStatus.QUEUED))
    s.commit()
    jid = s.query(Job).one().id
    s.close()
    with app.test_client() as c:
        r = c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"})
        undo = json.loads(r.headers["HX-Trigger"])["toast"]["undo"]
        app.secret_key = "a-different-key-after-restart"
        form = {
            "status": undo["status"],
            "from": undo["from"],
            "token": undo["token"],
            "clear_owner": undo["clear_owner"],
        }
        assert c.post(undo["url"], data=form).status_code == 409
    s = get_session(settings)
    try:
        j = s.get(Job, jid)
        assert j.status == JobStatus.APPROVED and j.profile_name == "bob"
    finally:
        s.close()
        reset_engine()


def test_mark_apply_failed_if_current_is_compare_and_set(db):
    s, _, _ = db
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    j = s.query(Job).one()
    at = j.updated_at
    repo = JobRepository(s)
    # successor approval changed the row after the claim: leave it alone
    j.profile_name = "bob"
    s.commit()
    assert repo.mark_apply_failed_if_current(j.id, at) is False
    s.rollback()
    s.expire_all()
    assert j.status == JobStatus.APPROVED and j.profile_name == "bob"
    # unchanged since the claim: fails it, optionally handing the owner back
    at2 = j.updated_at
    assert repo.mark_apply_failed_if_current(j.id, at2, release_owner=True) is True
    s.commit()
    s.expire_all()
    assert j.status == JobStatus.APPLY_FAILED and j.profile_name == ""


def test_apply_approved_failure_does_not_fail_a_successor_approval(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    s.add(_job(1, "", JobStatus.APPROVED))
    s.commit()
    calls = _patch_apply_env(monkeypatch)

    def failing_apply(job, **kw):
        # While the attempt runs, the approval is undone and re-approved
        # under bob (a successor), then the attempt raises.
        other = get_session(settings)
        try:
            row = other.query(Job).one()
            row.profile_name = "bob"
            other.commit()
        finally:
            other.close()
        calls.append(job.external_id)
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "apply_to_job", failing_apply)
    stats = pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert calls == ["j1"] and stats["failed"] == 0
    s.expire_all()
    j = s.query(Job).one()
    assert j.status == JobStatus.APPROVED and j.profile_name == "bob"


def test_claim_is_committed_before_the_slow_submit(db, monkeypatch):
    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    s.add(_job(1, "", JobStatus.APPROVED))
    s.commit()
    _patch_apply_env(monkeypatch)
    seen = {}

    def spy_apply(job, **kw):
        other = get_session(settings)  # a separate connection sees it
        try:
            seen["owner"] = other.query(Job).one().profile_name
        finally:
            other.close()
        return True

    monkeypatch.setattr(pipeline, "apply_to_job", spy_apply)
    pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    assert seen["owner"] == "alice"  # committed, so no write lock is held


def test_normal_run_queue_skips_approval_changed_after_login(db, monkeypatch):
    from unittest.mock import MagicMock

    s, settings, _ = db
    s.add_all([_job(1, "alice", JobStatus.APPROVED)])
    s.commit()
    jobs = s.query(Job).all()
    calls = _patch_apply_env(monkeypatch)

    class Driver:
        def login(self, user, pw):
            other = get_session(settings)
            try:
                row = other.query(Job).one()
                row.profile_name = "bob"  # re-approved under another profile
                other.commit()
            finally:
                other.close()

        def close(self):
            pass

    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: Driver())
    stats = {"applied": 0, "failed": 0, "skipped": 0}
    pipeline._process_approved_queue(
        approved_jobs=jobs,
        settings=settings,
        session=s,
        app_repo=MagicMock(),
        ai_client=object(),
        resume_tailor=object(),
        cover_letter_gen=object(),
        candidate_summary="",
        profile={},
        stats=stats,
    )
    assert calls == [] and stats["skipped"] == 1


@pytest.mark.parametrize(
    "text, expected",
    [
        ("remote - us, not in office, canada", ["US", "Canada"]),
        ("remote - us, not in person, canada", ["US", "Canada"]),
        ("us (except california (los angeles (la))), canada", ["US", "Canada"]),
        ("us [except alaska], canada", ["US", "Canada"]),
        (
            "us [canada (except quebec), except alaska], europe",
            ["US", "Canada", "Europe"],
        ),
        ("europe, not in us", ["Europe"]),
    ],
)
def test_region_exclusions_brackets_depth_and_workplace_phrases(text, expected):
    assert detect_regions_for(text) == expected


def test_deeply_nested_exclusions_stay_linear():
    import time

    from job_agent.utils.job_text import strip_exclusions

    text = "(" * 20000 + "except x" + ")" * 20000 + ", canada"
    start = time.perf_counter()
    assert strip_exclusions(text).endswith(", canada")
    assert time.perf_counter() - start < 1.0


def test_fresh_selection_cannot_claim_a_job_another_worker_is_submitting(db):
    from datetime import timedelta

    from job_agent.db.models import Application, ApplicationStatus
    from job_agent.db.repository import ApplicationRepository

    s, _, _ = db
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    job = s.query(Job).one()
    repo, apps = JobRepository(s), ApplicationRepository(s)
    # Worker A claims (short transaction) and is mid-submit.
    owner, at = job.profile_name, job.updated_at
    assert pipeline._claim_for_submit(s, repo, apps, job, owner, at, "alice")
    # Worker B selects afresh (sees A's committed version) and is refused.
    s.expire_all()
    job = s.query(Job).one()
    assert repo.claim_for_apply(job.id, "alice", "alice", job.updated_at) is False
    s.rollback()
    # A crashed worker's lease expires: the job becomes claimable again.
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.PENDING
    app.updated_at = app.updated_at - timedelta(hours=2)
    s.commit()
    s.expire_all()
    job = s.query(Job).one()
    assert repo.claim_for_apply(job.id, "alice", "alice", job.updated_at) is True


def test_empty_square_bracket_exclusion_is_exclusion_only():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("[Outside US]", remote_board=True)[0] is True
    assert classify_remote("Boston [except downtown]", remote_board=True)[0] is False


def test_nested_exclusion_cost_grows_linearly():
    import time

    from job_agent.utils.job_text import strip_exclusions

    def run(n):
        text = "(" * n + "a except x" + ")" * n + ", canada"
        start = time.perf_counter()
        out = strip_exclusions(text)
        return time.perf_counter() - start, out

    small, out = run(20000)
    assert out.endswith(", canada")
    big, _ = run(80000)
    assert big < max(small, 0.01) * 12  # 4x input; quadratic would be ~16x+


def test_failed_attempt_leaves_a_successors_in_flight_marker_alone(db, monkeypatch):
    from job_agent.db.models import Application, ApplicationStatus

    s, settings, tmp_path = db
    profiles = _profiles(tmp_path / "pr", alice="name: Dev\n")
    s.add(_job(1, "alice", JobStatus.APPROVED))
    s.commit()
    _patch_apply_env(monkeypatch)

    def failing_apply(job, **kw):
        # A successor worker re-claims the job (new version) with its own
        # in-flight marker, then this (old) attempt raises.
        other = get_session(settings)
        try:
            row = other.query(Job).one()
            row.description = "re-claimed"  # bumps updated_at
            app = other.query(Application).one()
            app.status = ApplicationStatus.PENDING
            app.error_message = "successor"
            other.commit()
        finally:
            other.close()
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "apply_to_job", failing_apply)
    pipeline.apply_approved(settings, str(profiles / "alice.yaml"))
    s.expire_all()
    app = s.query(Application).one()
    assert app.status == ApplicationStatus.PENDING and app.error_message == "successor"


def test_unmatched_openers_stay_linear_and_keep_their_text():
    import time

    from job_agent.utils.job_text import strip_exclusions

    start = time.perf_counter()
    out = strip_exclusions("(" * 20000 + "x")
    assert out == "(" * 20000 + "x"
    assert time.perf_counter() - start < 1.0
    assert strip_exclusions("us ((a except b) c, canada") == "us ((a) c, canada"
    assert strip_exclusions("(unclosed except x, canada") == "(unclosed "
