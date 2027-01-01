"""The walking-skeleton demo's registration bodies against the hub's real checks.

``scripts/demo-walking-skeleton.py`` registers Cosmos and OSO. Its own suites run
against a fake hub and the OpenAPI schema, neither of which applies the hub's
save-time rules, so the same bodies are checked here with the hub's own code.
"""

from __future__ import annotations

import argparse
import copy
import socket
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

from integration_hub import deps, mappings, registry

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "demo-walking-skeleton.py"
SECRET = "arn:aws:secretsmanager:us-east-2:000000000000:secret:galaxy/dev"


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    spec = spec_from_file_location("demo_walking_skeleton_hub", SCRIPT)
    assert spec is not None and spec.loader is not None
    demo = module_from_spec(spec)
    sys.modules[spec.name] = demo
    spec.loader.exec_module(demo)
    cfg = argparse.Namespace(
        cosmos_sim_url="https://cosmos.execute-api.us-east-2.amazonaws.com/_sim/cosmos",
        oso_sim_url="https://oso.execute-api.us-east-2.amazonaws.com/_sim/oso",
    )
    systems = ("cosmos", "oso")
    return {
        "integrationSystems": [
            demo._registry_entry_body(
                cfg,
                system,
                f"{SECRET}/integration-hub/registry/{system}/api-key",
                f"{SECRET}/integration-hub/registry/{system}/callback-hmac",
            )
            for system in systems
        ],
        "mappings": [
            body for system in systems for body in demo._mapping_bodies(system)
        ],
    }


def test_demo_registration__integration_systems_pass_the_hub_save_checks(
    document: dict[str, Any],
) -> None:
    """The bodies pass the hub's own save-time checks, which the schema cannot express.

    Regression: the first live run was refused ``400 InvalidInput`` because
    ``getWorkStatus`` had a ``{id}`` path placeholder and no ``pathParams`` entry,
    while the body was valid against the OpenAPI schema.
    """

    def public_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(deps, "get_resolver", lambda: public_resolver)
        for body in document["integrationSystems"]:
            entry = registry.validate_entry_payload(copy.deepcopy(body))
            status = next(op for op in entry.operations if op.name == "getWorkStatus")
            expected = "workOrderId" if entry.id == "cosmos" else "provisioningJobId"
            assert status.pathParams == {"id": expected}


def test_demo_registration__mapping_expressions_run_on_the_hub_engine(
    document: dict[str, Any],
) -> None:
    """Every mapping compiles and evaluates on the hub's real JSONata engine."""
    for mapping in document["mappings"]:
        system = mapping["systemId"]
        ref = "workOrderId" if system == "cosmos" else "provisioningJobId"
        request = {"serviceOrderItemId": "item-1", "siteId": "site-a"}
        response = {ref: "ref-1", "status": "completed"}
        data = request if mapping["direction"] == "request" else response
        mappings.compile_expression(mapping["expression"])
        result = mappings.evaluate_expression(
            mapping["expression"], data, timeout_ms=2000
        )
        suffix = mapping["id"].removeprefix(f"{system}-")
        if suffix == "activate-req":
            assert result["orderItemRef"] == "item-1"
            assert result["siteRef"] == "site-a"
        elif suffix == "activate-status":
            assert result == "completed"
        elif suffix in {"activate-resp", "getwork-resp"}:
            assert result["state"] == "completed"
            assert result["workRef"] == "ref-1"
        elif suffix == "cancel-req":
            assert result[ref] == "item-1"
        else:
            assert suffix == "listwork-req"
            assert result is None
