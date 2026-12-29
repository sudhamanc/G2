"""The DSL library is pure: it imports no AWS SDK and no galaxy_common (design D3)."""

from __future__ import annotations

import ast
import importlib
import pkgutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import galaxy_fulfillment_dsl
from galaxy_fulfillment_dsl.expand import Sample, expand

FORBIDDEN = {"boto3", "botocore", "galaxy_common", "psycopg"}
SRC = Path(galaxy_fulfillment_dsl.__file__).parent


def _imported_roots(path: Path) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_no_forbidden_imports_in_source() -> None:
    files = sorted(SRC.glob("*.py"))
    assert len(files) >= 8
    for f in files:
        assert not (_imported_roots(f) & FORBIDDEN), f.name


def test_importing_every_module_loads_no_forbidden_package() -> None:
    names = [m.name for m in pkgutil.iter_modules(galaxy_fulfillment_dsl.__path__)]
    assert {"models", "validate", "expand", "evaluate"} <= set(names)
    code = (
        "import importlib, sys\n"
        f"for n in {names!r}: importlib.import_module('galaxy_fulfillment_dsl.' + n)\n"
        f"bad = {sorted(FORBIDDEN)!r}\n"
        "sys.exit(1 if any(b in sys.modules for b in bad) else 0)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
    assert importlib.import_module("galaxy_fulfillment_dsl")


def test_capability_dry_run_performs_no_io() -> None:
    step = {
        "id": "activate",
        "kind": "callSystem",
        "capability": "activateService",
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT5S",
            "backoffCoefficient": 2,
            "maxInterval": "PT1M",
        },
        "timeout": "P10D",
        "ponr": False,
    }

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("dry run performed I/O or read the clock")

    with (
        patch("builtins.open", forbidden),
        patch("socket.socket", forbidden),
        patch("socket.create_connection", forbidden),
        patch("socket.getaddrinfo", forbidden),
        patch("urllib.request.urlopen", forbidden),
        patch("time.time", forbidden),
        patch("time.monotonic", forbidden),
    ):
        preview = expand({"dslVersion": "1.0", "steps": [step]}, Sample())

    assert preview.item_count == 1
    item = preview.items[0]
    assert item.attributes == {"capability": "activateService"}
    assert "system" not in item.to_dict()
