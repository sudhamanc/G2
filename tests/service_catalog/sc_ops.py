"""Scenario helpers over :class:`sc_harness.Api` (rules, patterns, dry runs)."""

from __future__ import annotations

import uuid
from typing import Any

from sc_harness import Api

RULES = "decompositionRule"
PATTERNS = "fulfillmentPattern"
AUTH = {"Authorization": "Bearer sentinel-caller-token"}

SAMPLE = {
    "sampleOrderItem": {
        "productSpecificationVersionId": str(uuid.uuid4()),
        "characteristics": {"bandwidthMbps": 100},
        "sites": [{"id": "A"}, {"id": "B"}, {"id": "C"}],
    }
}


def step(step_id: str = "a", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id, "kind": "callSystem", "system": "oso", "operation": "doIt",
        "completionMode": "callback", "dependsOn": [], "timeout": "P1D", "ponr": False,
        "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
    }  # fmt: skip
    return {**base, **kw}


def new_psv(api: Api, state: str = "active", **kw: Any) -> str:
    return api.catalog.put(str(uuid.uuid4()), state, **kw)


def target(spec_id: str, **kw: Any) -> dict[str, Any]:
    return {"serviceSpecificationId": spec_id, "serviceRole": "CFS", "multiplicity": "perItem", **kw}


def create_rule(api: Api, psv: str, spec_ids: list[str], role: str = "CFS", **kw: Any) -> dict[str, Any]:
    body = {"productSpecificationVersionId": psv, "targets": [target(s, serviceRole=role) for s in spec_ids], **kw}
    s, out, _ = api.call("POST", RULES, body, headers=AUTH)
    assert s == 201, out
    return out  # type: ignore[no-any-return]


def activate_rule(api: Api, rid: str) -> tuple[int, Any, dict[str, str]]:
    return api.call("PATCH", f"{RULES}/{rid}", {"lifecycleStatus": "active"}, headers=AUTH)


def create_pattern(api: Api, spec_id: str, steps: list[dict[str, Any]] | None = None, **kw: Any) -> dict[str, Any]:
    body = {"serviceSpecification": {"id": spec_id}, "steps": steps or [step()], **kw}
    s, out, _ = api.call("POST", PATTERNS, body)
    assert s == 201, out
    return out  # type: ignore[no-any-return]


def dry_run(api: Api, pid: str, body: Any = None) -> tuple[int, Any, dict[str, str]]:
    return api.call("POST", f"{PATTERNS}/{pid}/dryRun", body or SAMPLE)


def set_pattern_state(api: Api, pid: str, state: str) -> tuple[int, Any, dict[str, str]]:
    return api.call("PATCH", f"{PATTERNS}/{pid}", {"lifecycleStatus": state})


def publish_pattern(api: Api, spec_id: str, **kw: Any) -> str:
    """draft -> test -> dry run -> published; returns the pattern id."""
    pid = str(create_pattern(api, spec_id, **kw)["id"])
    assert set_pattern_state(api, pid, "test")[0] == 200
    assert dry_run(api, pid)[0] == 200
    s, b, _ = set_pattern_state(api, pid, "published")
    assert s == 200, b
    return pid
