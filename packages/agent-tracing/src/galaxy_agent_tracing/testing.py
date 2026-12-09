"""Sync-runner guard (design › Sync-runner guard, HLD Q3).

The ADK sync ``runner.run()`` executes the agent on a background worker
thread and loses OTel context (current Langfuse ADK docs), so
:func:`galaxy_agent_tracing.adk.run_agent` is the only sanctioned entry point
and it only iterates ``run_async``. This AST helper catches hand-rolled sync
runners that bypass the foundation.

**Adoption contract (one line per agent):** every agent change adds

    assert find_sync_runner_calls((src / "app.py").read_text()) == []

(or scans the whole agent package the same way). An agent that adopts the
foundation correctly is structurally safe; the guard catches the rest.
"""

from __future__ import annotations

import ast
import re

_RUNNER_RE = re.compile(r"runner", re.IGNORECASE)


def _object_name(node: ast.expr) -> str | None:
    """Best-effort dotted name of the object a call hangs off (lowercased)."""
    if isinstance(node, ast.Name):
        return node.id.lower()
    if isinstance(node, ast.Attribute):
        parent = _object_name(node.value)
        return f"{parent}.{node.attr.lower()}" if parent else node.attr.lower()
    if isinstance(node, ast.Call):
        # e.g. get_runner().run(...) — judge the factory call's own name.
        return _object_name(node.func)
    return None


def find_sync_runner_calls(source: str) -> list[int]:
    """Line numbers of ``X.run(...)`` calls where X matches /runner/i.

    ``run_async(...)`` is NOT flagged (the sanctioned async entry). A bare
    ``run(...)`` with no runner-like receiver is not flagged.
    """
    tree = ast.parse(source)
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "run":
            continue
        name = _object_name(func.value)
        if name is not None and _RUNNER_RE.search(name):
            hits.append(node.lineno)
    return sorted(hits)
