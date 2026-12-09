"""Test-only helpers for the library unit tests.

``FakeExecutor`` is re-exported from the shipped :mod:`galaxy_common.testing`
module (the canonical fake); ``FakeProvider`` is a local test helper (a
``ConnectionProvider`` returning one fixed connection) that is not part of the
shipped surface.
"""

from __future__ import annotations

from typing import Any

from galaxy_common.testing import FakeExecutor, FakeResult

__all__ = ["FakeExecutor", "FakeProvider", "FakeResult"]


class FakeProvider:
    """ConnectionProvider returning one fixed connection; records connect/invalidate."""

    def __init__(self, conn: FakeExecutor) -> None:
        self.conn = conn
        self.connect_count = 0
        self.invalidated: list[Any] = []

    def connect(self) -> FakeExecutor:
        self.connect_count += 1
        return self.conn

    def invalidate(self, conn: Any) -> None:
        self.invalidated.append(conn)
