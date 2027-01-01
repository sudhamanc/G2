"""Import-isolation tests for the gateway-guard Lambda package (task 3.4).

Pins design › Handlers and modules › One dependency set, two artifacts and
threat-model VI-7 / A-7: the guard Lambda bundles only the base dependency set,
so no module under ``galaxy_sample_agent.gateway_guard`` may import the agent
runtime, the evaluation harness, the test seam package, google-adk, litellm,
the MCP SDK or the tracing package.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

GUARD_ROOT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_sample_agent"
    / "gateway_guard"
)

FORBIDDEN_MODULE_PREFIXES = (
    "galaxy_sample_agent.runtime",
    "galaxy_sample_agent.evals",
    "galaxy_sample_agent.testing",
    "google",
    "litellm",
    "mcp",
    "galaxy_agent_tracing",
    "galaxy_common",
    "openai",
    "anthropic",
)

EXPECTED_MODULES = (
    "__init__.py",
    "config.py",
    "error_map.py",
    "interceptor.py",
    "handler.py",
)


def _guard_sources() -> list[tuple[Path, str]]:
    return [
        (path, path.read_text(encoding="utf-8"))
        for path in sorted(GUARD_ROOT.glob("*.py"))
    ]


def _imported_modules(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _is_forbidden(name: str) -> bool:
    return any(
        name == prefix or name.startswith(prefix + ".")
        for prefix in FORBIDDEN_MODULE_PREFIXES
    )


def test_gateway_guard_imports__package_has_its_modules() -> None:
    present = {path.name for path, _ in _guard_sources()}
    assert set(EXPECTED_MODULES) <= present, (
        f"gateway_guard is missing modules: {sorted(set(EXPECTED_MODULES) - present)}"
    )


def test_gateway_guard_imports__static_source_imports_no_agent_dependency() -> None:
    sources = _guard_sources()
    assert sources, "gateway_guard must contain its implementation modules"

    offending: list[str] = []
    for path, text in sources:
        tree = ast.parse(text, filename=str(path))
        for name in _imported_modules(tree):
            if _is_forbidden(name):
                offending.append(f"{path.name}: {name}")

    assert offending == [], f"gateway_guard imports a forbidden module: {offending}"


def test_gateway_guard_imports__importing_handler_loads_no_heavy_agent_module() -> None:
    probe = (
        "import json, sys\n"
        "import galaxy_sample_agent.gateway_guard.handler as h\n"
        "assert callable(h.lambda_handler)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"importing galaxy_sample_agent.gateway_guard.handler failed: "
        f"{result.stderr[-2000:]}"
    )
    loaded = json.loads(result.stdout.splitlines()[-1])
    offending = [name for name in loaded if _is_forbidden(name)]
    assert offending == [], (
        f"importing gateway_guard.handler loaded forbidden modules: {offending}"
    )
