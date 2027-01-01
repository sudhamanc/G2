"""Pytest configuration for the repository-level ``tests/`` tree.

Same-basename test modules in sibling directories
(``tests/{contract,integration,security}/test_walking_skeleton_demo.py`` and
the existing ``test_user_groups.py`` in three directories) collide in pytest's
default ``prepend`` import mode: pytest imports each module under its bare
basename, so the second file sees the first module already in ``sys.modules``
and raises ``ImportMismatchError`` (which breaks the pinned command
``uv run pytest tests/integration/test_walking_skeleton_demo.py
tests/contract/test_walking_skeleton_demo.py
tests/security/test_walking_skeleton_demo.py -q`` in one process).

The module import happens when a ``Module`` collector is collected, so this
conftest purges a stale same-basename ``test_*`` module from ``sys.modules``
in ``pytest_collectstart`` (just before ``Module.collect`` imports the file)
and in ``pytest_collect_file``/``pytest_pycollect_makemodule``. Helper modules
(``conftest``, ``fakedb``, ``principals`` …) are never touched, and every
directory keeps its own ``__pycache__``.

Test-owned configuration only; no production code is affected.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


def _purge_stale_module(file_path: Path) -> None:
    """Drop a same-basename test module imported from another path."""
    path = Path(file_path)
    if path.suffix != ".py" or not path.name.startswith("test_"):
        return
    module_name = path.stem
    existing = sys.modules.get(module_name)
    if existing is None:
        return
    existing_file = getattr(existing, "__file__", None)
    if existing_file is not None and Path(existing_file).resolve() == path.resolve():
        return
    sys.modules.pop(module_name, None)


@pytest.hookimpl(tryfirst=True)
def pytest_collectstart(collector: pytest.Collector) -> None:
    """Purge right before a collector collects (the Module import happens there)."""
    path = getattr(collector, "path", None)
    if isinstance(path, Path):
        _purge_stale_module(path)


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makemodule(module_path: Path, parent: pytest.Collector) -> None:
    """Purge when the Module collector is created."""
    _purge_stale_module(module_path)


@pytest.hookimpl(tryfirst=True)
def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> None:
    """Purge at file discovery (covers collectors that import eagerly)."""
    _purge_stale_module(file_path)
