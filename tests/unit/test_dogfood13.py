"""Regression tests for dogfood round 13."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from job_agent.ai.cover_letter import CoverLetterGenerator, strip_placeholders
from job_agent.ai.resume_tailor import ResumeTailor, safe_filename
from job_agent.config import Settings, load_profile
from job_agent.dashboard.formatting import safe_url
from job_agent.main import cli
from job_agent.orchestrator.pipeline_steps import build_candidate_summary
from job_agent.platforms.base import JobPosting
from job_agent.db.models import Platform


def _posting(company="Acme", title="Engineer"):
    return JobPosting(
        external_id="1",
        platform=Platform.REMOTIVE,
        title=title,
        company=company,
        description="Build things.",
    )


class TestCoverLetter:
    def test_strip_placeholders(self):
        text = "Hello\n\nSincerely,\n[Your Name]\n[Phone Number]\n[Email Address]"
        assert strip_placeholders(text) == "Hello\n\nSincerely,"

    def test_keeps_normal_brackets(self):
        assert "[1]" in strip_placeholders("See ref [1] here")

    def test_empty_letter_rejected(self):
        ai = MagicMock()
        ai.complete.return_value = "[Your Name]"
        gen = CoverLetterGenerator(ai, Settings())
        with pytest.raises(ValueError):
            gen.generate(_posting(), "Name: A B", [])

    def test_candidate_name_reaches_prompt(self):
        ai = MagicMock()
        ai.complete.return_value = "Dear team,\nSincerely,\nA B"
        CoverLetterGenerator(ai, Settings()).generate(_posting(), "Name: A B", [])
        assert '"A B"' in ai.complete.call_args.kwargs["prompt"]


class TestTailor:
    def test_empty_output_rejected(self):
        ai = MagicMock()
        ai.complete.return_value = "```markdown\n```"
        with pytest.raises(ValueError):
            ResumeTailor(ai, Settings()).tailor(_posting(), [], master_resume="x")

    def test_code_fence_stripped(self):
        ai = MagicMock()
        ai.complete.return_value = "```markdown\n# NAME\nbody\n```"
        out = ResumeTailor(ai, Settings()).tailor(_posting(), [], master_resume="x")
        assert out == "# NAME\nbody"

    def test_safe_filename_blocks_path_tricks(self):
        name = safe_filename("A/B ../Co: Ltd_123")
        assert "/" not in name and ".." not in name and ":" not in name


def test_candidate_summary_has_no_currency_assumption():
    profile = {
        "personal": {"full_name": "A B"},
        "search": {"salary_minimum": 800000, "country": "Nigeria"},
    }
    summary = build_candidate_summary(profile)
    assert "Name: A B" in summary
    assert "Nigeria" in summary
    assert "$" not in summary


def test_safe_url():
    assert safe_url("https://x.io/a") == "https://x.io/a"
    assert safe_url("javascript:alert(1)") == ""
    assert safe_url(" JaVaScRiPt:alert(1)") == ""
    assert safe_url("data:text/html,x") == ""
    assert safe_url(None) == ""


class TestProfileLoading:
    @pytest.mark.parametrize(
        "content,needle",
        [
            ("name: 'x\nsearch: [", "not valid YAML"),
            ("- a\n- b\n", "must be a YAML mapping"),
            ("", "is empty"),
            ("search: nope\n", "'search' must be a mapping"),
        ],
    )
    def test_bad_profiles(self, tmp_path, content, needle):
        p = tmp_path / "p.yaml"
        p.write_text(content)
        with pytest.raises(ValueError, match=needle):
            load_profile(p)


class TestCliErrors:
    def test_missing_profile_is_one_line(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        res = CliRunner().invoke(
            cli, ["run", "-p", str(tmp_path / "nope.yaml"), "--once"]
        )
        assert res.exit_code == 1
        assert "File not found" in res.output
        assert "Traceback" not in res.output

    def test_debug_keeps_traceback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        res = CliRunner().invoke(
            cli,
            [
                "--log-level",
                "DEBUG",
                "run",
                "-p",
                str(tmp_path / "nope.yaml"),
                "--once",
            ],
        )
        assert isinstance(res.exception, FileNotFoundError)


def test_bot_tokens_accept_prefixed_and_legacy_env(monkeypatch):
    monkeypatch.setenv("JOB_AGENT_TELEGRAM_BOT_TOKEN", "new-token")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "legacy-token")
    s = Settings()
    assert s.telegram_bot_token == "new-token"
    assert s.discord_bot_token == "legacy-token"


class TestRequestGuards:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from job_agent.dashboard.app import create_app

        app = create_app(Settings(database_url=f"sqlite:///{tmp_path}/t.db"))
        app.config["TESTING"] = True
        return app.test_client()

    def test_cross_origin_post_refused(self, client):
        r = client.post("/feed/1/skip", headers={"Origin": "http://evil.example"})
        assert r.status_code == 403

    def test_cross_site_fetch_metadata_refused(self, client):
        r = client.post("/feed/1/skip", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403

    def test_same_origin_post_allowed(self, client):
        r = client.post("/feed/1/skip", headers={"Origin": "http://localhost"})
        assert r.status_code != 403

    def test_dns_rebinding_host_refused(self, client):
        r = client.get("/health", headers={"Host": "evil.example"})
        assert r.status_code == 400

    def test_security_headers(self, client):
        r = client.get("/health")
        assert r.headers["X-Frame-Options"] == "DENY"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
