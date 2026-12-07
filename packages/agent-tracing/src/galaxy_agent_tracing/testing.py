"""Sync-runner guard (design › Sync-runner guard, HLD Q3).

The adoption contract: every agent change adds a one-line test
``assert find_sync_runner_calls((src / "app.py").read_text()) == []``.
"""

from __future__ import annotations


def find_sync_runner_calls(source: str) -> list[int]:
    """Line numbers of ``X.run(...)`` where X matches /runner/i (task 2.5)."""
    raise NotImplementedError
