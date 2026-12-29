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


DOC_DIRS: list = []


def _doc(output_dir, name):
    """Fake generated-document path; records the directory it was told to use."""
    DOC_DIRS.append(output_dir)
    return f"{output_dir}/{name}" if output_dir else name


def _patch_apply_env(
    monkeypatch,
    *,
    login_error=None,
    apply_error=None,
    creds=True,
    on_login=None,
    on_apply=None,
    on_open=None,
    submitted=True,
    confirmed=True,
    job_open=True,
):
    """Fake browser, driver, AI and credentials; the real apply_to_job runs.

    Returns the list of external ids the driver actually submitted.
    """
    import contextlib
    from types import SimpleNamespace

    calls = []

    class Cred:
        username = "u"
        encrypted_password = "p"

    class Driver:
        last_apply_confirmed = confirmed

        def login(self, user, pw):
            if on_login:
                on_login()
            if login_error:
                raise login_error

        def is_job_open(self, posting):
            if on_open:
                on_open(posting)
            return job_open

        def apply(self, posting, resume_path, cover_letter_path=""):
            calls.append(posting.external_id)
            if on_apply:
                on_apply(posting)
            if apply_error:
                raise apply_error
            return submitted

        def close(self):
            pass

    @contextlib.contextmanager
    def fake_browser(plat, settings):
        yield object()

    monkeypatch.setattr(pipeline, "AIClient", lambda *a, **k: object())
    monkeypatch.setattr(
        pipeline,
        "ResumeTailor",
        lambda *a, **k: SimpleNamespace(
            tailor_and_save=lambda posting, skills, output_dir=None: _doc(
                output_dir, "r.pdf"
            )
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "CoverLetterGenerator",
        lambda *a, **k: SimpleNamespace(
            generate_and_save=lambda posting, summary, skills, output_dir=None: _doc(
                output_dir, "c.pdf"
            )
        ),
    )
    monkeypatch.setattr(pipeline, "_open_browser", fake_browser)
    monkeypatch.setattr(pipeline, "get_platform_driver", lambda *a, **k: Driver())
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


@pytest.mark.parametrize("form", [{"profile": ""}, {}])  # an unknown name is refused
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
        r = c.post(f"/feed/{jid}/apply", data={"profile": "bob.yaml"})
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


def test_deeply_nested_exclusions_stay_linear(monkeypatch):
    from job_agent.utils.job_text import strip_exclusions

    from tests.unit.linear_helpers import assert_linear

    text = "(" * 20000 + "except x" + ")" * 20000 + ", canada"
    assert_linear(monkeypatch, lambda: strip_exclusions(text), len(text))
    assert strip_exclusions(text).endswith(", canada")


def test_empty_square_bracket_exclusion_is_exclusion_only():
    from job_agent.utils.job_text import classify_remote

    assert classify_remote("[Outside US]", remote_board=True)[0] is True
    assert classify_remote("Boston [except downtown]", remote_board=True)[0] is False


def test_nested_exclusion_cost_grows_linearly(monkeypatch):
    from job_agent.utils.job_text import strip_exclusions

    from tests.unit.linear_helpers import scanned_chars

    def cost(n):
        text = "(" * n + "a except x" + ")" * n + ", canada"
        return scanned_chars(monkeypatch, lambda: strip_exclusions(text))

    small, big = cost(20000), cost(80000)
    # Exactly proportional for a linear parser; quadratic would be ~16x.
    assert big <= small * 4.5


def test_unmatched_openers_stay_linear_and_keep_their_text(monkeypatch):
    from job_agent.utils.job_text import strip_exclusions

    from tests.unit.linear_helpers import assert_linear

    text = "(" * 20000 + "x"
    assert_linear(monkeypatch, lambda: strip_exclusions(text), len(text))
    assert strip_exclusions(text) == text
    assert strip_exclusions("us ((a except b) c, canada") == "us ((a) c, canada"
    assert strip_exclusions("(unclosed except x, canada") == "(unclosed "
