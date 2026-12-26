"""Run the dashboard wired to the offline fake board, for manual testing.

    HOME=/tmp/fakehome uv run python -m tests.e2e.fake_board.serve --seed 5

Seeds queued Dice jobs whose postings live on the fake board (plus a fake Dice
login), then serves the dashboard with every browser platform routed to
``FakeBoardDriver``. Approve jobs and press Apply approved: the applications
are submitted to the local form only. Refuses to run against your real HOME.
"""

from __future__ import annotations

import argparse
import os
import pwd
import sys
from pathlib import Path


def _seed(settings, board, count: int) -> None:
    from job_agent.db.models import Job, JobStatus, MatchResult, Platform
    from job_agent.db.repository import CredentialRepository
    from job_agent.db.session import get_session
    from job_agent.utils.crypto import encrypt

    s = get_session(settings)
    try:
        CredentialRepository(s).upsert(
            Platform.DICE, "fake@example.com", encrypt("not-a-real-password")
        )
        for i in range(count):
            ext = f"fake-{os.getpid()}-{i}"
            title = f"Fake Board Engineer {i + 1}"
            job = Job(
                external_id=ext,
                platform=Platform.DICE,
                title=title,
                company=f"Fake Co {i + 1}",
                url=board.job_url(ext, title),
                status=JobStatus.QUEUED,
                description="A posting served by the offline fake board.",
            )
            s.add(job)
            s.flush()
            s.add(MatchResult(job_id=job.id, score=0.95 - i * 0.01, reasoning="Fake."))
        s.commit()
    finally:
        s.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=5015)
    # Fixed by default: seeded job URLs keep working after a restart.
    parser.add_argument("--board-port", type=int, default=5115)
    parser.add_argument("--seed", type=int, default=0, help="queued fake jobs to add")
    args = parser.parse_args(argv)

    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if Path.home().resolve() == real_home:
        print("Refusing to run with your real HOME; set HOME to a scratch dir.")
        return 2

    from tests.e2e.fake_board.driver import default_browsers_path

    # Playwright looks for browsers under HOME, which now points elsewhere.
    os.environ.setdefault(
        "PLAYWRIGHT_BROWSERS_PATH", str(default_browsers_path(real_home))
    )

    from job_agent.config import load_settings
    from job_agent.dashboard.app import create_app
    from job_agent.db.session import init_db
    from tests.e2e.fake_board import FakeBoard, install

    board = FakeBoard(port=args.board_port).start()
    install(lambda obj, name, value: setattr(obj, name, value))
    settings = load_settings()
    # Never an explicit JOB_AGENT_DATABASE_URL: always the scratch HOME's DB.
    settings.database_url = ""
    settings.dashboard.port = args.port  # alert links point at this dashboard
    init_db(settings)
    if args.seed:
        _seed(settings, board, args.seed)
    print(f"Fake board: {board.url}  Dashboard: http://127.0.0.1:{args.port}")
    try:
        create_app(settings).run(host="127.0.0.1", port=args.port, threaded=True)
    finally:
        board.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
