"""`job-agent run --discover-only` reaches the engine."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from job_agent.main import cli


def _invoke(*args):
    engine = MagicMock()
    with (
        patch("job_agent.main.load_settings", return_value=MagicMock()),
        patch("job_agent.main.init_db"),
        patch("job_agent.orchestrator.engine.OrchestratorEngine", return_value=engine),
    ):
        result = CliRunner().invoke(cli, ["run", "-p", "p.yaml", *args])
    assert result.exit_code == 0, result.output
    return engine


def test_discover_only_once():
    engine = _invoke("--once", "--discover-only")
    assert engine.run_once.call_args.kwargs["discover_only"] is True


def test_default_is_full_run():
    engine = _invoke("--once")
    assert engine.run_once.call_args.kwargs["discover_only"] is False


def test_discover_only_scheduled():
    engine = _invoke("--discover-only")
    assert engine.start.call_args.kwargs["discover_only"] is True
