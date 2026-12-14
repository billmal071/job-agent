"""Main orchestration engine with APScheduler integration."""

from __future__ import annotations

import os
import signal
import threading
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.blocking import BlockingScheduler

from job_agent.config import Settings
from job_agent.db.models import RunStatus
from job_agent.db.repository import AgentRunRepository
from job_agent.db.session import get_session
from job_agent.orchestrator.pipeline import run_outcome, run_pipeline
from job_agent.utils.logging import bind_contextvars, clear_contextvars, get_logger

log = get_logger(__name__)


class OrchestratorEngine:
    """Main run loop with scheduling support."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._current_run_id: int | None = None

    def run_once(
        self,
        profile_path: str,
        platform: str | None = None,
        *,
        skip_activity_check: bool = False,
        discover_only: bool = False,
        on_progress=None,
    ) -> dict[str, int]:
        """Run the pipeline once."""
        session = get_session(self.settings)
        run_repo = AgentRunRepository(session)

        agent_run = run_repo.create(
            profile_name=profile_path,
            platform=platform or "all",
        )
        session.commit()
        self._current_run_id = agent_run.id

        # Bind run context so all downstream logs include run_id
        bind_contextvars(run_id=agent_run.id, platform=platform or "all")

        try:
            if not skip_activity_check:
                now = datetime.now()
                hour = now.hour
                if not (
                    self.settings.agent.activity_start_hour
                    <= hour
                    < self.settings.agent.activity_end_hour
                ):
                    log.info("outside_activity_window", hour=hour)
                    run_repo.finish(
                        agent_run.id,
                        RunStatus.CANCELLED,
                        error_message="Outside activity window",
                    )
                    session.commit()
                    return {
                        "discovered": 0,
                        "matched": 0,
                        "applied": 0,
                        "queued": 0,
                        "skipped": 0,
                    }

            stats = run_pipeline(
                self.settings,
                profile_path,
                platform,
                discover_only=discover_only,
                on_progress=on_progress,
            )

            outcome, message = run_outcome(stats)
            run_repo.finish(
                agent_run.id,
                RunStatus.FAILED if outcome == "failed" else RunStatus.COMPLETED,
                error_message=message,
                jobs_discovered=stats["discovered"],
                jobs_matched=stats["matched"],
                jobs_applied=stats["applied"],
                jobs_queued=stats["queued"],
                jobs_skipped=stats["skipped"],
            )
            session.commit()
            return stats

        except (KeyboardInterrupt, SystemExit):
            # Ctrl-C / SIGTERM mid-run: don't leave the row RUNNING forever.
            session.rollback()
            run_repo.finish(
                agent_run.id,
                RunStatus.CANCELLED,
                error_message="Interrupted by signal before the run finished",
            )
            session.commit()
            raise
        except Exception as e:
            run_repo.finish(
                agent_run.id,
                RunStatus.FAILED,
                error_message=str(e),
            )
            session.commit()
            raise
        finally:
            self._current_run_id = None
            clear_contextvars()
            session.close()

    def start(
        self,
        profile_path: str,
        platform: str | None = None,
        *,
        discover_only: bool = False,
    ) -> None:
        """Start the scheduled pipeline."""
        log.info(
            "scheduler_starting",
            interval=self.settings.agent.schedule_interval,
            profile=profile_path,
        )

        self._recover_orphans()

        scheduler = BlockingScheduler()
        scheduler.add_job(
            self.run_once,
            "interval",
            minutes=self.settings.agent.schedule_interval,
            args=[profile_path, platform],
            kwargs={"discover_only": discover_only},
            id="pipeline",
            next_run_time=datetime.now(timezone.utc),  # Run immediately first
            max_instances=1,
            coalesce=True,
        )

        stop_count = 0

        def _on_signal(signum, _frame):
            nonlocal stop_count
            stop_count += 1
            name = signal.Signals(signum).name
            if stop_count == 1:
                log.info("scheduler_stop_requested", signal=name)
                # Stop scheduling; a run in progress is allowed to finish.
                threading.Thread(
                    target=scheduler.shutdown, kwargs={"wait": False}, daemon=True
                ).start()
            else:
                log.warning("scheduler_forced_exit", signal=name)
                self._cancel_current_run()
                os._exit(130)

        previous = {
            sig: signal.signal(sig, _on_signal)
            for sig in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            scheduler.start()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            log.info("scheduler_stopped")

    def _cancel_current_run(self) -> None:
        """Mark this process's in-flight run CANCELLED (forced shutdown)."""
        run_id = self._current_run_id
        if run_id is None:
            return
        session = get_session(self.settings)
        try:
            AgentRunRepository(session).finish(
                run_id,
                RunStatus.CANCELLED,
                error_message="Interrupted by forced shutdown",
            )
            session.commit()
        except Exception as e:
            log.warning("cancel_current_run_failed", error=str(e))
        finally:
            session.close()

    def _recover_orphans(self, older_than: timedelta = timedelta(hours=2)) -> None:
        """Mark RUNNING rows left by a killed process as FAILED.

        There is no heartbeat, so age is the only signal; the threshold spares
        a live run owned by another process (dashboard or ``run --once``).
        """
        session = get_session(self.settings)
        try:
            count = AgentRunRepository(session).mark_orphaned_running(
                older_than=older_than
            )
            session.commit()
            if count:
                log.warning("orphaned_runs_marked_failed", count=count)
        except Exception as e:
            log.warning("orphaned_run_cleanup_failed", error=str(e))
        finally:
            session.close()
