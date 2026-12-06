"""Shared builders for the DSL tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parent / "fixtures"
KNOWN = {"cosmos", "oso", "nrm", "cpq"}


def known(system: str) -> bool:
    return system in KNOWN


def retry(**kw: Any) -> dict[str, Any]:
    base = {
        "maxAttempts": 3,
        "initialInterval": "PT5S",
        "backoffCoefficient": 2,
        "maxInterval": "PT1M",
    }
    return {**base, **kw}


def call(step_id: str = "a", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "system": "oso",
        "operation": "doIt",
        "completionMode": "callback",
        "dependsOn": [],
        "retryPolicy": retry(),
        "timeout": "P1D",
        "ponr": False,
    }
    return {**base, **kw}


def doc(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"dslVersion": "1.0", "steps": list(steps)}


def act1() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((FIXTURES / "act1.json").read_text())
    return copy.deepcopy(loaded)


def without(step: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in step.items() if k not in keys}
