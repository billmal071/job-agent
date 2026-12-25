"""Offline job board + ATS form for end-to-end apply tests (test-only).

``FakeBoard`` serves job pages and a generic application form on 127.0.0.1;
``FakeBoardDriver`` is a platform driver that applies through the real
``ExternalATSApplicator``. Nothing here can reach a real site: the driver
refuses any URL that is not on the loopback interface.
"""

from tests.e2e.fake_board.driver import FakeBoardDriver, install
from tests.e2e.fake_board.server import FakeBoard

__all__ = ["FakeBoard", "FakeBoardDriver", "install"]
