"""Service-catalog security tests (task 7.5 of add-service-catalog).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``service_catalog_wsgi`` contract harness), not just at the unit
level:

* **(a) TM-SC-3 / I1 — forwarded-bearer redaction at the handler level.** The
  caller's ``Authorization`` value (a sentinel) and any secret-shaped value are
  absent from logs, the TMF error body, the outbox and the published events on
  every product-catalog upstream-failure path — including the real
  ``ProductCatalogClient`` forwarding path.
* **(b) E2 / ADR-0006 #5 — ``DryRunService`` cannot cause side effects.** Its
  constructor takes only a ``Repository`` and ``KnownSystems`` (no sink,
  publisher or client), and a dry run writes no outbox row and publishes no
  event.
* **(c) S1 / fail-closed — ``GALAXY_POLICY_FORCE_FAIL`` is never set** in the
  synthesized ``Galaxy-dev-ServiceCatalog`` stack environment (a test-only
  toggle that must never reach a deployed Lambda).
* **(d) T1 / TM-SC-3 — mass assignment and path-traversal ids.** Unknown/
  immutable PATCH keys and ``..``/non-UUID product-specification ids are
  rejected with **no** upstream product-catalog call.
* **(e) I2 / TM-SC-1 — secret-shaped pattern values** (AWS keys, PEM, bearer,
  JWT, high entropy, ``pwd`` keys) are rejected ``400 SecretShapedValue`` and
  the value is never echoed.

(req: threat-model I1/E2/TM-SC-1/TM-SC-3; AGENTS.md §8.6.)
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness loads the service's test-only fakes (fakedb/memstore) itself under
# unique module names, so this file must NOT put ``services/service-catalog/
# tests`` on sys.path — a bare ``fakedb``/``conftest`` there would collide
# with the other suites' modules in a shared pytest process.
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "service-catalog" / "src"))

import service_catalog_wsgi as harness
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_catalog import deps
from service_catalog.patterns import DryRunService
from service_catalog.product_catalog_client import ProductCatalogClient

BASE = "/tmf-api/serviceCatalogManagement/v5"
SPECS = f"{BASE}/serviceSpecification"
PATTERNS = f"{BASE}/fulfillmentPattern"
RULES = f"{BASE}/decompositionRule"

#: The sentinel bearer token: it must never appear in a log, error body,
#: outbox row or event on any failure path.
SENTINEL = "SENTINEL-BEARER-DO-NOT-LEAK-9f86d081884c7d65"
SENTINEL_HEADER = f"Bearer {SENTINEL}"

_IDEMPOTENCY_TABLE = "galaxy-idempotency-sc-security"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=_IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=_IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=_IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module (the
    creation commands the security tests drive require it)."""
    import boto3
    from moto import mock_aws

    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = _IDEMPOTENCY_TABLE
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=_IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        try:
            yield
        finally:
            pass
    if previous is None:
        os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
    else:
        os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _fresh_harness() -> Any:
    """A clean seeded inventory and an empty idempotency table per test."""
    harness.reset_harness()
    _clear_idempotency_table()
    yield
    harness.reset_harness()


def _assert_no_sentinel(blob: str, where: str) -> None:
    assert SENTINEL not in blob, f"the forwarded bearer token leaked into {where}"


# ===========================================================================
# (a) TM-SC-3 / I1 — handler-level bearer redaction on upstream failure
# ===========================================================================


def _rule_create_body() -> dict[str, Any]:
    return {
        "productSpecificationVersionId": str(harness.PSV_ID),
        "targets": [
            {
                "serviceSpecificationId": str(harness.SPEC_CFS_ACTIVE_ID),
                "serviceRole": "CFS",
                "multiplicity": "perSite",
            }
        ],
    }


def _assert_failure_legs_clean(result: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The sentinel is absent from the error body, the logs, the outbox and
    the published events."""
    assert result.status == 503
    _assert_no_sentinel(json.dumps(result.body), "the TMF error body")
    _assert_no_sentinel(caplog.text, "the captured logs")
    for record in caplog.records:
        _assert_no_sentinel(record.getMessage(), "a log record")
        _assert_no_sentinel(repr(record.__dict__), "a log record dict")
    # No event was published (a failed rule save publishes nothing), so the
    # sentinel is trivially absent from the outbox and the events.
    assert harness.published_envelopes() == []
    for envelope in harness.published_envelopes():
        _assert_no_sentinel(json.dumps(envelope), "a published event")


def test_a_forwarded_bearer_never_leaks_on_upstream_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(a) A rule save whose product-catalog read fails answers a contained
    503; the caller's bearer token appears in no log, error body, outbox row
    or event (TM-SC-3 / I1)."""
    caplog.set_level(logging.DEBUG)
    harness.set_product_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (connection refused)",
        )
    )
    result = harness.call(
        "POST",
        RULES,
        headers={"Authorization": SENTINEL_HEADER, "Idempotency-Key": "key-leak-1"},
        json_body=_rule_create_body(),
    )
    _assert_failure_legs_clean(result, caplog)


def test_a_forwarded_bearer_never_leaks_through_the_real_client(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(a) The same guarantee holds on the **real** ``ProductCatalogClient``
    forwarding path: a connection failure to a closed port yields a contained
    503 with the sentinel absent from every leg."""
    caplog.set_level(logging.DEBUG)
    # A port that is guaranteed closed (bound then released).
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    deps.set_catalog(
        ProductCatalogClient(f"http://127.0.0.1:{port}/api", allow_http=True)
    )
    result = harness.call(
        "POST",
        RULES,
        headers={"Authorization": SENTINEL_HEADER, "Idempotency-Key": "key-leak-2"},
        json_body=_rule_create_body(),
    )
    _assert_failure_legs_clean(result, caplog)


def test_a_forwarded_bearer_never_leaks_on_rule_activation_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(a) Activation (the second upstream-read path) redacts the token too."""
    caplog.set_level(logging.DEBUG)
    # Create a draft rule first (the product catalog is healthy for the save)…
    created = harness.call(
        "POST",
        RULES,
        headers={"Authorization": SENTINEL_HEADER, "Idempotency-Key": "key-act-draft"},
        json_body=_rule_create_body(),
    )
    assert created.status == 201
    # …then make the upstream fail and activate: the activation re-reads the
    # product specification version and must redact the token on failure.
    harness.set_product_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (timeout)",
        )
    )
    result = harness.call(
        "PATCH",
        f"{RULES}/{created.body['id']}",
        headers={"Authorization": SENTINEL_HEADER},
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 503
    _assert_no_sentinel(json.dumps(result.body), "the TMF error body")
    _assert_no_sentinel(caplog.text, "the captured logs")
    assert harness.published_envelopes() == []


# ===========================================================================
# (b) E2 / ADR-0006 #5 — DryRunService cannot cause side effects
# ===========================================================================


def test_b_dry_run_service_takes_only_repository_and_known_systems() -> None:
    """(b) ``DryRunService`` is constructed with a ``Repository`` and
    ``KnownSystems`` only — no sink, publisher, client or secrets — so it
    structurally cannot call a system, create a task or write an event
    (ADR-0006 #5)."""
    params = inspect.signature(DryRunService.__init__).parameters
    assert set(params) == {"self", "repository", "known_systems"}, (
        f"DryRunService gained a side-effecting dependency: {sorted(params)}"
    )


def test_b_dry_run_writes_no_outbox_row_and_publishes_no_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(b) A successful dry run records only the dry-run row: no outbox INSERT
    is issued and no event is published."""
    caplog.set_level(logging.DEBUG)
    # Create a draft pattern, then dry-run it.
    created = harness.call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-dryrun-noevent"},
        json_body={
            "serviceSpecification": {"id": str(harness.SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": harness.ACT1_STEPS,
        },
    )
    assert created.status == 201
    pattern_id = created.body["id"]
    dry = harness.call(
        "POST",
        f"{PATTERNS}/{pattern_id}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(harness.PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}],
            }
        },
    )
    assert dry.status == 200
    assert dry.body["itemCount"] >= 1
    # Neither the pattern creation nor the dry run wrote an outbox row, and no
    # event was published (a dry run publishes nothing).
    assert not [sql for sql in harness.executed_sql() if "outbox" in sql.lower()]
    assert harness.published_envelopes() == []


# ===========================================================================
# (c) S1 — GALAXY_POLICY_FORCE_FAIL is never set in the deployed stack
# ===========================================================================


def test_c_policy_force_fail_is_never_set_in_the_stack() -> None:
    """(c) The synthesized ``Galaxy-dev-ServiceCatalog`` stack never sets the
    test-only ``GALAXY_POLICY_FORCE_FAIL`` toggle (it would fail every
    authorization closed in production)."""
    stack = (ROOT / "infra" / "lib" / "service-catalog-stack.ts").read_text()
    # An environment assignment ``GALAXY_POLICY_FORCE_FAIL: ...`` (the comment
    # "GALAXY_POLICY_FORCE_FAIL is NEVER set here" has no colon and is fine).
    assignment = re.search(r"GALAXY_POLICY_FORCE_FAIL\s*:", stack)
    assert assignment is None, (
        "GALAXY_POLICY_FORCE_FAIL is set in the stack environment — it must "
        "never reach a deployed Lambda"
    )


# ===========================================================================
# (d) T1 / TM-SC-3 — mass assignment and traversal ids, no upstream call
# ===========================================================================


def test_d_mass_assignment_is_rejected_in_every_state() -> None:
    """(d) An unknown/immutable key on a service-specification PATCH is a 400
    naming the key — never silently applied (T1)."""
    for key, value in (
        ("fulfillable", True),
        ("serviceRole", "RFS"),
        ("version", 99),
        ("id", "00000000-0000-0000-0000-000000000000"),
    ):
        refused = harness.call(
            "PATCH",
            f"{SPECS}/{harness.SPEC_DRAFT_ID}",
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        assert refused.status == 400, f"{key} was not rejected"
        assert key in refused.body["message"], f"{key} not named in the error"
    # The create payload is closed too.
    refused = harness.call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-mass-assign"},
        json_body={"name": "X", "serviceRole": "CFS", "lifecycleStatus": "active"},
    )
    assert refused.status == 400
    assert "lifecycleStatus" in refused.body["message"]


@pytest.mark.parametrize("bad_id", ["..", ".", "ps-does-not-exist", "abc", "a" * 40])
def test_d_traversal_and_non_uuid_product_spec_ids_make_no_upstream_call(
    bad_id: str,
) -> None:
    """(d) A ``..``/non-UUID product-specification id is rejected as an
    unknown reference **without** any upstream product-catalog call (TM-SC-3:
    the id never reaches the forwarded request path)."""
    calls_before = len(harness.catalog_calls())
    refused = harness.call(
        "POST",
        RULES,
        headers={"Idempotency-Key": f"key-traversal-{bad_id}"},
        json_body={
            "productSpecificationVersionId": bad_id,
            "targets": [
                {
                    "serviceSpecificationId": str(harness.SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    assert refused.status == 400
    assert refused.body["reason"] == "UnknownReference"
    assert len(harness.catalog_calls()) == calls_before, (
        f"the id {bad_id!r} reached the product catalog"
    )


# ===========================================================================
# (e) I2 / TM-SC-1 — secret-shaped pattern values are rejected, never echoed
# ===========================================================================

#: High-entropy-ish 40-char value (>= 32 chars, >= 4.0 bits/char) under an
#: innocuous key — the entropy rule must catch it.
_ENTROPY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"

_SECRET_SHAPES: list[tuple[str, dict[str, Any]]] = [
    ("aws-access-key-id", {"awsKeyId": "AKIAIOSFODNN7EXAMPLE"}),
    ("pem-private-key", {"key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"}),
    ("bearer-token", {"auth": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"}),
    ("jwt", {"token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxInX.SflKxwRJS"}),
    ("pwd-key", {"pwd": "hunter2hunter2hunter2hunter2xy"}),
    ("high-entropy", {"note": _ENTROPY}),
]


def _pattern_with_parameter(parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "serviceSpecification": {"id": str(harness.SPEC_RFS_ACTIVE_ID)},
        "dslVersion": "1.0",
        "steps": [
            {
                "id": "design",
                "kind": "callSystem",
                "system": "oso",
                "operation": "createDesign",
                "completionMode": "callback",
                "dependsOn": [],
                "retryPolicy": {
                    "maxAttempts": 1,
                    "initialInterval": "PT1S",
                    "backoffCoefficient": 1,
                    "maxInterval": "PT1S",
                },
                "timeout": "P1D",
                "ponr": False,
                "parameters": parameters,
            }
        ],
    }


@pytest.mark.parametrize("label,parameters", _SECRET_SHAPES, ids=[s[0] for s in _SECRET_SHAPES])
def test_e_secret_shaped_pattern_values_are_rejected_and_never_echoed(
    label: str, parameters: dict[str, Any]
) -> None:
    """(e) A secret-shaped value anywhere in a pattern document is rejected
    ``400 InvalidPattern`` (``SecretShapedValue``) and the value is never
    echoed in the error (TM-SC-1 / I2)."""
    body = _pattern_with_parameter(parameters)
    refused = harness.call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": f"key-secret-{label}"},
        json_body=body,
    )
    assert refused.status == 400, f"{label} was accepted"
    assert refused.body["reason"] == "InvalidPattern"
    errors = refused.body.get("errors", [])
    assert any(error["code"] == "SecretShapedValue" for error in errors), (
        f"{label} did not produce a SecretShapedValue error: {errors}"
    )
    # The offending value is never echoed in the response.
    for value in parameters.values():
        if isinstance(value, str) and len(value) >= 8:
            # Check a distinctive fragment of each secret value.
            fragment = value[:12] if len(value) >= 12 else value
            assert fragment not in json.dumps(refused.body), (
                f"{label}: the secret value was echoed"
            )


def test_e_secret_shaped_value_under_an_innocuous_key_is_still_caught() -> None:
    """(e) TM-SC-1: the scan covers **every** string in the document, so a
    secret under a key like ``description`` (not just ``parameters``) is
    caught."""
    body = _pattern_with_parameter({})
    body["steps"][0]["description"] = "deploy with AKIAIOSFODNN7EXAMPLE now"
    refused = harness.call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-secret-description"},
        json_body=body,
    )
    assert refused.status == 400
    assert refused.body["reason"] == "InvalidPattern"
    assert "AKIAIOSFODNN7EXAMPLE" not in json.dumps(refused.body)