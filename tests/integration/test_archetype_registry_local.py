"""Local integration suite: the archetype/modifier registry across both catalogs.

Task 8.2 of ``add-archetype-registry``. The real router + handler pipelines of
``service_catalog`` and ``product_catalog`` run in-process over the contract
WSGI harnesses, with moto for the DynamoDB idempotency data plane and the
harness fakes for DSQL/VP/hub/registry peers (the
``tests/integration/test_reference_data_local.py`` pattern).

Everything is local — no AWS, no network. The fail-closed matrix (peer
timeouts/5xx/SSM/allowlist/paging) lives in
``test_archetype_registry_fail_closed_local.py``.

Flows covered (each a spec-delta scenario or a threat-model verification
item — see ``factory/test-report.md``):

- **Seed catalogue through the API:** six active archetypes and eight active
  modifier definitions listed by the service catalog; the seeded product
  specifications carry their declarations.
- **The demo story (sync + async legs):** create → read → content edit →
  retire; exactly one ``ArchetypeStateChangeEvent`` / ``ModifierStateChangeEvent``
  per create/retirement through the transactional outbox and the real
  ``OutboxSink`` publisher leg; zero events on content edits, rejections,
  resolution and negative routes; one immutable audit record per change
  (prior/new values on edits) with the request correlation id.
- **Idempotency (moto DynamoDB):** a replay returns the original result and
  writes no second definition/event; a failed command does not consume its key.
- **Cedar fail-closed:** ``GALAXY_POLICY_FORCE_FAIL=true`` → 503
  ``PolicyServiceUnavailable`` on every registry and declaration mutation;
  deny → 403; unauthenticated → 401; reads stay authentication-only.
- **Resolution:** base pattern, variant matched, multi-pair condition,
  deterministic identical responses, stale declaration 409, retired archetype
  409, query input 400/404, and the fail-closed 503 with the real client.
- **Guards across environments:** active declarations (including a ``prod``
  version id) block archetype retirement and domain edits (409 naming the
  specification version); F-3 modifier condition guard; valid edits succeed.
- **Product-catalog declaration lifecycle:** create, draft patch (with prior/
  new audit + correlation id), invalid patch (no audit), transition with a
  retired archetype (409 ``StaleDeclaration``, state unchanged, no event),
  fix-then-activate (one event), promotion approval/rollback and rollback
  stale 409 / fail-closed 503.
- **Negative routes (V-2):** ``DELETE``/``PUT`` and non-GET resolution methods
  answer TMF 404 and write nothing.
- **Legacy rows (V-4/R-3):** an active version without a declaration reads
  without one, and the registry guards ignore it.

Run (from the repository root)::

    uv run pytest tests/integration/test_archetype_registry_local.py -q
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import product_catalog_wsgi as pc  # noqa: E402
import service_catalog_wsgi as sc  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.tmf import TmfApiError, TmfErrorKind  # noqa: E402
from product_catalog.service_catalog_client import (  # noqa: E402
    ArchetypeView,
    ModifierView,
)
from service_catalog.product_catalog_client import (  # noqa: E402
    ModifierDeclarationView,
    ProductSpecView,
)

#: The harnesses set fake AWS credentials via ``os.environ.setdefault`` at
#: import; scope that pollution to this module (reference-data precedent).
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module."""
    import boto3
    from moto import mock_aws

    table = "galaxy-idempotency-ar-local"
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = table
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
            else:
                os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _isolate() -> Any:
    """Fresh seeded state for both harnesses + an empty idempotency table."""
    pc.reset_harness()
    sc.reset_harness()
    _clear_idempotency_table()
    yield


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


SC_API = "/tmf-api/serviceCatalogManagement/v5"
PC_API = "/tmf-api/productCatalogManagement/v5"
ARCHETYPES = f"{SC_API}/archetype"
MODIFIERS = f"{SC_API}/modifier"
RESOLUTION = f"{SC_API}/archetypeResolution"
PATTERNS = f"{SC_API}/fulfillmentPattern"
AUDIT_RECORDS = f"{SC_API}/auditRecord"
PC_SPECS = f"{PC_API}/productSpecification"
PC_AUDIT = f"{PC_API}/auditRecord"
PC_PROMOTIONS = f"{PC_API}/promotionRequest"

IDS = sc.registry_ids()
ALL_MODIFIERS = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


def _archetype_id(code: str) -> str:
    return IDS[f"archetype_{code.replace('-', '_')}"]


def _modifier_id(code: str) -> str:
    snake = "".join("_" + ch.lower() if ch.isupper() else ch for ch in code)
    return IDS[f"modifier_{snake}"]


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, f"expected {status}, got {result.status}: {result.body}"
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")


def _patch(path: str, body: object, **headers: Any) -> Any:
    return sc.call(
        "PATCH",
        path,
        headers=headers or None,
        json_body=body,
        content_type="application/merge-patch+json",
    )


def _sc_patch(path: str, body: object, **headers: Any) -> Any:
    return sc.call(
        "PATCH",
        path,
        headers=headers or None,
        json_body=body,
        content_type="application/merge-patch+json",
    )


def _pc_patch(path: str, body: object, **headers: Any) -> Any:
    return pc.call(
        "PATCH",
        path,
        headers=headers or None,
        json_body=body,
        content_type="application/merge-patch+json",
    )


# --- shared contract fixtures ------------------------------------------------


def _managed_declaration(install: str = "self") -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": install},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "siteBound", "value": "yes"},
    ]


def _pure_declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
    ]


def _managed_views(install: str = "self") -> tuple[ModifierDeclarationView, ...]:
    return tuple(
        ModifierDeclarationView(
            modifier=item["modifier"],
            value=item.get("value"),
            minimum=item.get("minimum"),
            maximum=item.get("maximum"),
        )
        for item in _managed_declaration(install=install)
    )


def _pure_views() -> tuple[ModifierDeclarationView, ...]:
    return tuple(
        ModifierDeclarationView(
            modifier=item["modifier"],
            value=item.get("value"),
            minimum=item.get("minimum"),
            maximum=item.get("maximum"),
        )
        for item in _pure_declaration()
    )


def _archetype_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "pattern": {"id": str(sc.PATTERN_DELIVERY_ID)},
        "ponrMilestone": "Delivery confirmed",
        "applicableModifiers": ["billingModel"],
    }
    body.update(overrides)
    return body


def _modifier_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "code": "warrantyCoverage",
        "name": "Warranty coverage",
        "effect": "Adds warranty coverage",
        "valueType": "enumerated",
        "allowedValues": ["none", "standard", "extended"],
    }
    for key, value in overrides.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    return body


def _pc_create_spec(
    name: str = "Managed SD-WAN",
    declaration: dict[str, Any] | None = None,
    key: str = "pc-key-1",
    **extra: Any,
) -> Any:
    body: dict[str, Any] = {
        "name": name,
        "archetype": "managed-hardware-service",
        "modifiers": _managed_declaration(),
    }
    if declaration is not None:
        body.update(declaration)
    body.update(extra)
    return pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": key},
        json_body=body,
    )


def _pc_outbox() -> list[dict[str, Any]]:
    return pc.dsql().tables.get("product_catalog_outbox", [])


def _sc_outbox() -> list[dict[str, Any]]:
    return sc.reference_dsql().outbox


# ===========================================================================
# 1. Seed catalogue through the API
# ===========================================================================


def test_archetype_registry__seeded_registry_and_product_declarations_listed() -> None:
    """The six seeded archetypes, eight modifiers and the seeded product
    declarations are readable through the real routers."""
    archetypes = sc.call("GET", f"{ARCHETYPES}?status=active&limit=100")
    assert archetypes.status == 200, archetypes.body
    assert archetypes.headers["x-total-count"] == "6"
    by_code = {item["code"]: item for item in archetypes.body}
    assert set(by_code) == {
        "shared-connectivity",
        "dedicated-connectivity",
        "managed-hardware-service",
        "unified-communications",
        "pure-service",
        "professional-services",
    }
    managed = by_code["managed-hardware-service"]
    assert managed["name"] == "Managed Hardware + Service"
    assert set(managed["applicableModifiers"]) == set(ALL_MODIFIERS)
    assert managed["ponrMilestone"] == "Service activated"
    assert managed["patternVariants"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert managed["patternVariants"][0]["ponrMilestone"] == "Construction complete"

    modifiers = sc.call("GET", f"{MODIFIERS}?status=active&limit=100")
    assert modifiers.status == 200, modifiers.body
    assert modifiers.headers["x-total-count"] == "8"
    by_code_mod = {item["code"]: item for item in modifiers.body}
    assert set(by_code_mod) == set(ALL_MODIFIERS)
    assert by_code_mod["delivery"]["allowedValues"] == [
        "onNet",
        "offNet",
        "partner",
        "external",
    ]
    assert by_code_mod["quantitySeat"]["valueType"] == "integer"
    assert by_code_mod["quantitySeat"]["minimum"] == 1
    assert by_code_mod["quantitySeat"]["maximum"] == 10000
    assert "allowedValues" not in by_code_mod["quantitySeat"]

    # Product-catalog seeded versions carry their declarations (V-4/backfill).
    specs = pc.call("GET", f"{PC_SPECS}?limit=100")
    assert specs.status == 200, specs.body
    assert specs.headers["x-total-count"] == "4"
    by_id = {item["id"]: item for item in specs.body}
    active = by_id[str(pc.SPEC_ACTIVE_ID)]
    assert active["archetype"] == "managed-hardware-service"
    assert len(active["modifiers"]) == 8
    for spec_id in (str(pc.SPEC_DRAFT_ID), str(pc.SPEC_TEST_ID), str(pc.SPEC_REFERENCED_ID)):
        assert by_id[spec_id]["archetype"] == "pure-service"
        assert len(by_id[spec_id]["modifiers"]) == 3


# ===========================================================================
# 2. Demo story: create → read → edit → retire, with the event/audit legs
# ===========================================================================


def test_archetype_registry__demo_story__create_read_edit_retire_events_and_audit() -> (
    None
):
    """Create → read → content edit → retire through the API; one event per
    create/retirement (outbox + publisher), zero on the content edit, and the
    audit rows carry prior/new values, actor and correlation id."""
    created = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "ar-demo-1", "X-Correlation-Id": "corr-create"},
        json_body=_archetype_body(),
    )
    assert created.status == 201, created.body
    archetype_id = created.body["id"]
    assert created.headers.get("location")
    assert created.body["status"] == "active"
    assert created.body["code"] == "ship-and-bill"

    read = sc.call("GET", f"{ARCHETYPES}/{archetype_id}")
    assert read.status == 200
    assert read.body["id"] == archetype_id

    envelopes = sc.published_envelopes()
    assert len(envelopes) == 1
    assert envelopes[0]["type"] == "galaxy.service-catalog.ArchetypeStateChangeEvent"
    assert envelopes[0]["subject"] == archetype_id
    assert envelopes[0]["correlationid"] == "corr-create"
    assert envelopes[0]["data"]["event"]["archetype"] == {
        "id": archetype_id,
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "status": "active",
    }
    assert len(_sc_outbox()) == 1
    assert _sc_outbox()[0]["id"] == envelopes[0]["id"]

    edited = _sc_patch(
        f"{ARCHETYPES}/{archetype_id}",
        {"description": "Hardware-only sale fulfilled by shipment and billing."},
        **{"X-Correlation-Id": "corr-edit"},
    )
    assert edited.status == 200, edited.body
    assert edited.body["description"] == "Hardware-only sale fulfilled by shipment and billing."
    assert len(sc.published_envelopes()) == 1, "a content edit publishes nothing"
    assert len(_sc_outbox()) == 1

    rows = sc.audit_rows()
    created_row = next(row for row in rows if row["action"] == "created")
    assert created_row["entity_type"] == "archetype"
    assert created_row["entity_id"] == archetype_id
    assert created_row["environment"] == "dev"
    assert created_row["correlation_id"] == "corr-create"
    assert created_row["actor_type"] == "human"
    edited_row = next(row for row in rows if row["action"] == "updated")
    assert edited_row["correlation_id"] == "corr-edit"
    assert edited_row["old_values"].get("description") is None
    assert (
        edited_row["new_values"]["description"]
        == "Hardware-only sale fulfilled by shipment and billing."
    )

    retired = _sc_patch(
        f"{ARCHETYPES}/{archetype_id}",
        {"status": "retired"},
        **{"X-Correlation-Id": "corr-retire"},
    )
    assert retired.status == 200, retired.body
    assert retired.body["status"] == "retired"
    envelopes = sc.published_envelopes()
    assert len(envelopes) == 2, "one event per accepted retirement"
    assert envelopes[-1]["subject"] == archetype_id
    assert envelopes[-1]["correlationid"] == "corr-retire"
    assert envelopes[-1]["data"]["event"]["archetype"]["status"] == "retired"
    assert len(_sc_outbox()) == 2
    assert _sc_outbox()[-1]["id"] == envelopes[-1]["id"]

    retired_rows = [row for row in sc.audit_rows() if row["action"] == "lifecycleTransition"]
    assert len(retired_rows) == 1
    assert retired_rows[0]["correlation_id"] == "corr-retire"
    assert retired_rows[0]["old_values"]["lifecycleStatus"] == "active"
    assert retired_rows[0]["new_values"]["lifecycleStatus"] == "retired"

    # Still readable and in the unfiltered collection; excluded from active.
    assert sc.call("GET", f"{ARCHETYPES}/{archetype_id}").body["status"] == "retired"
    active = sc.call("GET", f"{ARCHETYPES}?status=active&limit=100")
    assert all(item["id"] != archetype_id for item in active.body)
    unfiltered = sc.call("GET", f"{ARCHETYPES}?limit=100")
    assert any(item["id"] == archetype_id and item["status"] == "retired" for item in unfiltered.body)


def test_archetype_registry__modifier_demo_story__events_and_audit() -> None:
    """Create and retire a modifier definition: one event each, content edit
    none, audit actions created/lifecycleTransition with environment dev."""
    created = sc.call(
        "POST",
        MODIFIERS,
        headers={"Idempotency-Key": "md-demo-1", "X-Correlation-Id": "md-corr-1"},
        json_body=_modifier_body(),
    )
    assert created.status == 201, created.body
    modifier_id = created.body["id"]
    assert len(sc.published_envelopes()) == 1
    assert (
        sc.published_envelopes()[0]["type"]
        == "galaxy.service-catalog.ModifierStateChangeEvent"
    )
    assert sc.published_envelopes()[0]["data"]["event"]["modifier"]["status"] == "active"
    assert len(_sc_outbox()) == 1

    edited = _sc_patch(
        f"{MODIFIERS}/{modifier_id}",
        {"name": "Warranty coverage extended", "effect": "Adds warranty coverage."},
    )
    assert edited.status == 200, edited.body
    assert len(sc.published_envelopes()) == 1, "a content edit publishes nothing"
    edited_row = next(row for row in sc.audit_rows() if row["action"] == "updated")
    assert edited_row["entity_type"] == "modifier"
    assert edited_row["old_values"]["name"] == "Warranty coverage"
    assert edited_row["new_values"]["name"] == "Warranty coverage extended"
    assert edited_row["environment"] == "dev"

    retired = _sc_patch(f"{MODIFIERS}/{modifier_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    assert len(sc.published_envelopes()) == 2
    assert sc.published_envelopes()[-1]["subject"] == modifier_id
    assert (
        sc.published_envelopes()[-1]["data"]["event"]["modifier"]["status"] == "retired"
    )
    assert len(_sc_outbox()) == 2
    transition_rows = [
        row for row in sc.audit_rows() if row["action"] == "lifecycleTransition"
    ]
    assert len(transition_rows) == 1
    assert transition_rows[0]["entity_id"] == modifier_id


# ===========================================================================
# 3. Idempotency (moto DynamoDB) — replay + failed command keeps its key
# ===========================================================================


def test_archetype_registry__idempotency_replay_returns_original_and_single_event() -> (
    None
):
    """Scenario: Re-submission with the same key returns the original result."""
    first = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-replay"},
        json_body=_archetype_body(),
    )
    assert first.status == 201, first.body
    replay = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-replay"},
        json_body=_archetype_body(),
    )
    assert replay.status == 201, replay.body
    assert replay.body["id"] == first.body["id"]
    listed = sc.call("GET", f"{ARCHETYPES}?limit=100")
    assert listed.headers["x-total-count"] == "7", "exactly one archetype exists"
    assert len(sc.published_envelopes()) == 1, "the replay publishes no second event"
    assert len(_sc_outbox()) == 1
    assert len(sc.audit_rows()) == 1


def test_archetype_registry__idempotency_failed_command_does_not_consume_key() -> (
    None
):
    """A rejected command (400) does not consume its Idempotency-Key: the same
    key retried with a valid payload still creates (design › DynamoDB)."""
    # Missing ``code`` → 400.
    failed = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-fail"},
        json_body={"name": "No Code", "pattern": {"id": str(sc.PATTERN_DELIVERY_ID)}, "ponrMilestone": "Delivery confirmed", "applicableModifiers": ["billingModel"]},
    )
    assert failed.status == 400, failed.body
    # Same key with a valid payload is NOT a replay of the failure.
    retried = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-fail"},
        json_body=_archetype_body(),
    )
    assert retried.status == 201, retried.body
    assert sc.call("GET", f"{ARCHETYPES}?limit=100").headers["x-total-count"] == "7"
    assert len(sc.published_envelopes()) == 1


# ===========================================================================
# 4. Cedar fail-closed, deny and authentication
# ===========================================================================


def test_archetype_registry__policy_force_fail__every_mutation_503_and_reads_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GALAXY_POLICY_FORCE_FAIL=true → 503 PolicyServiceUnavailable on every
    registry mutation AND every product-catalog declaration mutation; reads
    stay available (no Cedar call on reads); nothing stored, audited or
    published."""
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    for method, path, body in (
        ("POST", ARCHETYPES, _archetype_body()),
        ("PATCH", f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"description": "x"}),
        ("POST", MODIFIERS, _modifier_body()),
        ("PATCH", f"{MODIFIERS}/{_modifier_id('install')}", {"name": "x"}),
    ):
        headers: dict[str, str] = {}
        if method == "POST":
            headers["Idempotency-Key"] = "key-force-fail"
        result = sc.call(
            method,
            path,
            headers=headers,
            json_body=body,
            content_type="application/merge-patch+json" if method == "PATCH" else "application/json",
        )
        assert result.status == 503, result.body
        assert result.body["reason"] == "PolicyServiceUnavailable"
    pc_created = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "key-force-fail-pc"},
        json_body={
            "name": "Force Fail Spec",
            "archetype": "pure-service",
            "modifiers": _pure_declaration(),
        },
    )
    assert pc_created.status == 503, pc_created.body
    assert pc_created.body["reason"] == "PolicyServiceUnavailable"

    # Reads stay available.
    assert sc.call("GET", ARCHETYPES).status == 200
    assert sc.call("GET", MODIFIERS).status == 200
    assert pc.call("GET", PC_SPECS).status == 200
    # Nothing stored, audited, published.
    assert sc.call("GET", ARCHETYPES).headers["x-total-count"] == "6"
    assert sc.call("GET", MODIFIERS).headers["x-total-count"] == "8"
    assert pc.call("GET", PC_SPECS).headers["x-total-count"] == "4"
    assert sc.audit_rows() == []
    assert sc.published_envelopes() == []
    assert _sc_outbox() == []
    assert _pc_outbox() == []


def test_archetype_registry__policy_deny__403_nothing_changed() -> None:
    """The deny fake → 403 on registry and declaration mutations; nothing
    stored, audited or published."""
    sc.set_policy(decision="EXPLICIT_DENY")
    refused = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-deny"},
        json_body=_archetype_body(),
    )
    assert refused.status == 403, refused.body
    assert refused.body["reason"] == "Forbidden"
    patch_refused = _sc_patch(f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"description": "x"})
    assert patch_refused.status == 403
    assert sc.call("GET", ARCHETYPES).headers["x-total-count"] == "6"
    assert sc.audit_rows() == []
    assert sc.published_envelopes() == []
    assert _sc_outbox() == []

    pc.set_policy(decision="EXPLICIT_DENY")
    pc_refused = _pc_create_spec(key="key-deny-pc")
    assert pc_refused.status == 403, pc_refused.body
    assert pc.call("GET", PC_SPECS).headers["x-total-count"] == "4"
    assert _pc_outbox() == []


def test_archetype_registry__unauthenticated_401_every_route() -> None:
    """Missing bearer token → TMF 401 on every registry and declaration route."""
    targets = [
        ("GET", ARCHETYPES, None),
        ("GET", MODIFIERS, None),
        ("GET", f"{ARCHETYPES}/{_archetype_id('pure-service')}", None),
        ("GET", f"{MODIFIERS}/{_modifier_id('install')}", None),
        ("GET", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}", None),
        ("POST", ARCHETYPES, _archetype_body()),
        ("PATCH", f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"description": "x"}),
        ("POST", MODIFIERS, _modifier_body()),
        ("PATCH", f"{MODIFIERS}/{_modifier_id('install')}", {"name": "x"}),
        ("GET", f"{AUDIT_RECORDS}?entityType=archetype", None),
    ]
    for method, path, body in targets:
        headers: dict[str, Any] = {"Authorization": None}
        if method == "POST":
            headers["Idempotency-Key"] = "key-unauth"
        result = sc.call(
            method,
            path,
            headers=headers,
            json_body=body,
            content_type="application/merge-patch+json" if method == "PATCH" else "application/json",
        )
        _assert_tmf_error(result, 401)
    pc_refused = pc.call(
        "POST",
        PC_SPECS,
        headers={"Authorization": None, "Idempotency-Key": "key-unauth-pc"},
        json_body={
            "name": "Unauth Spec",
            "archetype": "pure-service",
            "modifiers": _pure_declaration(),
        },
    )
    _assert_tmf_error(pc_refused, 401)
    assert sc.call("GET", ARCHETYPES).headers["x-total-count"] == "6"
    assert pc.call("GET", PC_SPECS).headers["x-total-count"] == "4"


def test_archetype_registry__any_authenticated_caller_can_read() -> None:
    """Authentication-only reads: a customer-project-manager token reads the
    registry and resolves a specification."""
    sc.set_caller(sc.PM_CALLER)
    assert sc.call("GET", ARCHETYPES).status == 200
    assert sc.call("GET", MODIFIERS).status == 200
    assert sc.call("GET", f"{ARCHETYPES}/{_archetype_id('pure-service')}").status == 200
    assert sc.call("GET", f"{MODIFIERS}/{_modifier_id('install')}").status == 200


# ===========================================================================
# 5. Resolution — base, variant, deterministic, no side effects
# ===========================================================================


def test_archetype_registry__resolution_base_and_variant_and_deterministic() -> None:
    """Base pattern, matching variant, multi-pair condition, determinism and
    read-only (no event/outbox/audit) through the real handler."""
    base_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(
            id=base_id,
            lifecycle_status="active",
            archetype="managed-hardware-service",
            modifiers=_managed_views(install="self"),
        )
    )
    base = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={base_id}")
    assert base.status == 200, base.body
    assert base.body["matchedVariant"] is None
    assert base.body["resolvedPattern"]["id"] == IDS["pattern_managed_hardware_service"]
    assert base.body["resolvedPattern"]["version"] == 4
    assert base.body["ponrMilestone"] == {
        "name": "Service activated",
        "stepId": "service-activated",
    }
    assert any(item["modifier"] == "install" and item["value"] == "self" for item in base.body["modifiers"])

    variant_id = str(uuid.uuid4())
    variant_views = tuple(
        ModifierDeclarationView(modifier="buildRequired", value="yes")
        if item.modifier == "buildRequired"
        else item
        for item in _managed_views()
    )
    sc.set_product(
        ProductSpecView(
            id=variant_id,
            lifecycle_status="active",
            archetype="managed-hardware-service",
            modifiers=variant_views,
        )
    )
    first = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={variant_id}")
    second = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={variant_id}")
    assert first.status == second.status == 200
    assert first.body == second.body, "resolution is deterministic"
    assert first.body["matchedVariant"]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert first.body["matchedVariant"]["ponrMilestone"] == "Construction complete"
    assert first.body["resolvedPattern"]["id"] == IDS["pattern_construction"]
    assert first.body["resolvedPattern"]["version"] == 8
    assert first.body["ponrMilestone"] == {
        "name": "Construction complete",
        "stepId": "construction-complete",
    }
    assert sc.published_envelopes() == []
    assert _sc_outbox() == []
    assert sc.audit_rows() == []

    # Scenario: Changing the configured milestone changes resolution. Re-point
    # the buildRequired=yes variant at another published pattern whose PONR step
    # is ``Build approved`` and resolve again — the result changes immediately.
    managed_id = _archetype_id("managed-hardware-service")
    patched = _sc_patch(
        f"{ARCHETYPES}/{managed_id}",
        {
            "patternVariants": [
                {
                    "condition": [{"modifier": "buildRequired", "value": "yes"}],
                    "pattern": {"id": str(sc.PATTERN_BUILD_APPROVED_ID)},
                    "ponrMilestone": "Build approved",
                }
            ]
        },
    )
    assert patched.status == 200, patched.body
    assert sc.published_envelopes() == [], "a guarded content edit publishes nothing"
    assert _sc_outbox() == []
    re_resolved = sc.call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId={variant_id}"
    )
    assert re_resolved.status == 200, re_resolved.body
    assert re_resolved.body["matchedVariant"]["ponrMilestone"] == "Build approved"
    assert re_resolved.body["resolvedPattern"]["id"] == str(
        sc.PATTERN_BUILD_APPROVED_ID
    )
    assert re_resolved.body["resolvedPattern"]["version"] == 2
    assert re_resolved.body["ponrMilestone"] == {
        "name": "Build approved",
        "stepId": "approve",
    }


def test_archetype_registry__resolution_query_inputs_and_conflicts() -> None:
    """Resolution: missing/empty → 400; malformed/unknown → 404; stale
    declaration → 409; retired archetype → 409 (all naming the offender)."""
    missing = sc.call("GET", RESOLUTION)
    _assert_tmf_error(missing, 400)
    assert missing.body["reason"] == "InvalidInput"
    assert "productSpecificationVersionId" in missing.body["message"]
    empty = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId=")
    _assert_tmf_error(empty, 400)
    assert empty.body["reason"] == "InvalidInput"

    malformed = sc.call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId=ps-does-not-exist"
    )
    _assert_tmf_error(malformed, 404)
    assert malformed.body["reason"] == "NotFound"
    assert "ps-does-not-exist" in malformed.body["message"]
    unknown_id = str(uuid.uuid4())
    unknown = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={unknown_id}")
    _assert_tmf_error(unknown, 404)
    assert unknown_id in unknown.body["message"]

    # Stale declaration: a non-applicable modifier on a pure-service version.
    stale_id = str(uuid.uuid4())
    stale_views = _pure_views() + (
        ModifierDeclarationView(modifier="install", value="self"),
    )
    sc.set_product(
        ProductSpecView(
            id=stale_id,
            lifecycle_status="active",
            archetype="pure-service",
            modifiers=stale_views,
        )
    )
    stale = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={stale_id}")
    _assert_tmf_error(stale, 409)
    assert stale.body["reason"] == "StaleDeclaration"
    assert "install" in stale.body["message"]

    # Retired archetype (the stale pure view above is not picked up by the
    # retire guard read because the fake filters by the requested archetype and
    # the stale view also matches pure-service; retire it after inserting a
    # non-matching view only if needed — here the guard will see the stale
    # pure-service view and refuse the retirement, so remove it first).
    sc.reset_harness()
    sc.set_product(
        ProductSpecView(
            id=str(uuid.uuid4()),
            lifecycle_status="active",
            archetype="managed-hardware-service",
            modifiers=_managed_views(),
        )
    )
    pure_id = _archetype_id("pure-service")
    retired = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    events_after_retire = len(sc.published_envelopes())
    active_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(
            id=active_id,
            lifecycle_status="active",
            archetype="pure-service",
            modifiers=_pure_views(),
        )
    )
    resolved_retired = sc.call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId={active_id}"
    )
    _assert_tmf_error(resolved_retired, 409)
    assert resolved_retired.body["reason"] == "StateConflict"
    assert "pure-service" in resolved_retired.body["message"]
    assert "retired" in resolved_retired.body["message"]
    assert len(sc.published_envelopes()) == events_after_retire


def test_archetype_registry__resolution_legacy_spec_without_archetype_is_stale() -> (
    None
):
    """A version without an archetype declaration resolves to 409 StaleDeclaration."""
    legacy_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(id=legacy_id, lifecycle_status="active", archetype=None)
    )
    stale = sc.call("GET", f"{RESOLUTION}?productSpecificationVersionId={legacy_id}")
    _assert_tmf_error(stale, 409)
    assert stale.body["reason"] == "StaleDeclaration"
    assert "archetype" in stale.body["message"]


# ===========================================================================
# 6. Guards span all environments; F-3; valid edits succeed
# ===========================================================================


def test_archetype_registry__guards_active_spec_in_prod_blocks_retirement_and_edit() -> (
    None
):
    """An active specification in another environment (a ``prod`` version id)
    blocks archetype retirement and a modifier domain edit, 409 naming the
    version; nothing changes and nothing is audited/published."""
    prod_id = "6b1c2d3e-0000-4000-8000-00000000f001"
    sc.set_product(
        ProductSpecView(
            id=prod_id,
            lifecycle_status="active",
            archetype="pure-service",
            modifiers=_pure_views(),
        )
    )
    pure_id = _archetype_id("pure-service")
    refused = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert prod_id in refused.body["message"]
    assert sc.call("GET", f"{ARCHETYPES}/{pure_id}").body["status"] == "active"
    assert sc.published_envelopes() == []
    assert _sc_outbox() == []
    assert sc.audit_rows() == []
    # The guard read asks the peer for pure-service (no environment filter:
    # the client itself is proven environment-free by the unit client suite).
    assert sc.catalog_list_calls()[-1]["archetype"] == "pure-service"

    # F-3: removing a value used by an active archetype condition → 409.
    build_id = _modifier_id("buildRequired")
    f3 = _sc_patch(f"{MODIFIERS}/{build_id}", {"allowedValues": ["no"]})
    _assert_tmf_error(f3, 409)
    assert "buildRequired" in f3.body["message"]
    assert "managed-hardware-service" in f3.body["message"]
    assert sc.call("GET", f"{MODIFIERS}/{build_id}").body["allowedValues"] == [
        "yes",
        "no",
    ]


def test_archetype_registry__guards_modifier_domain_edit_vs_active_spec() -> None:
    """Removing ``pro`` from ``install`` with an active spec declaring it is a
    409 naming the version; removing an unused value succeeds."""
    version_id = "6b1c2d3e-0000-4000-8000-00000000f002"
    sc.set_product(
        ProductSpecView(
            id=version_id,
            lifecycle_status="active",
            archetype="managed-hardware-service",
            modifiers=_managed_views(install="pro"),
        )
    )
    install_id = _modifier_id("install")
    refused = _sc_patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "takeover", "none"]}
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert version_id in refused.body["message"]
    assert "install" in refused.body["message"]
    assert "pro" in refused.body["message"]
    assert sc.call("GET", f"{MODIFIERS}/{install_id}").body["allowedValues"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert sc.audit_rows() == []
    assert sc.published_envelopes() == []

    # The same edit is allowed when no active spec declares the removed value.
    sc.reset_harness()
    for install_value in ("self", "pro"):
        sc.set_product(
            ProductSpecView(
                id=str(uuid.uuid4()),
                lifecycle_status="active",
                archetype="managed-hardware-service",
                modifiers=_managed_views(install=install_value),
            )
        )
    allowed = _sc_patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "pro", "takeover"]}
    )
    assert allowed.status == 200, allowed.body
    assert allowed.body["allowedValues"] == ["self", "pro", "takeover"]
    assert sc.published_envelopes() == [], "a domain edit publishes no event"
    assert len(sc.audit_rows()) == 1


def test_archetype_registry__guards_retire_archetype_referenced_by_active_spec_409() -> (
    None
):
    """Retiring an archetype referenced by an active spec is 409 naming the
    version; nothing written."""
    version_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(
            id=version_id,
            lifecycle_status="active",
            archetype="pure-service",
            modifiers=_pure_views(),
        )
    )
    pure_id = _archetype_id("pure-service")
    refused = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert version_id in refused.body["message"]
    assert sc.call("GET", f"{ARCHETYPES}/{pure_id}").body["status"] == "active"
    assert sc.published_envelopes() == []
    assert sc.audit_rows() == []
    assert _sc_outbox() == []


def test_archetype_registry__guards_ignore_legacy_active_row_without_declaration() -> (
    None
):
    """V-4/R-3: a declaration-less active product specification row is ignored
    by the registry guards (retirement and a domain edit succeed)."""
    legacy_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(id=legacy_id, lifecycle_status="active", archetype=None)
    )
    pure_id = _archetype_id("pure-service")
    retired = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    assert retired.body["status"] == "retired"
    assert len(sc.published_envelopes()) == 1
    assert len(sc.audit_rows()) == 1

    install_id = _modifier_id("install")
    edited = _sc_patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "pro", "takeover"]}
    )
    assert edited.status == 200, edited.body
    assert edited.body["allowedValues"] == ["self", "pro", "takeover"]


# ===========================================================================
# 7. Product-catalog declaration lifecycle (create/patch/transition/rollback)
# ===========================================================================


def test_product_catalog__declaration__create_patch_audit_and_transition_stale() -> (
    None
):
    """Create with declaration; draft patch with prior/new audit + correlation
    id; invalid patch writes no audit; stale activation 409 StaleDeclaration
    with state unchanged and no event; fix-then-activate publishes one event."""
    created = _pc_create_spec(key="decl-create-1")
    assert created.status == 201, created.body
    spec_id = created.body["id"]
    assert created.body["archetype"] == "managed-hardware-service"
    assert len(created.body["modifiers"]) == 8
    assert len(_pc_outbox()) == 0, "creation publishes no lifecycle event"

    patched = _pc_patch(
        f"{PC_SPECS}/{spec_id}",
        {"modifiers": _managed_declaration(install="pro")},
        **{"X-Correlation-Id": "corr-9"},
    )
    assert patched.status == 200, patched.body
    assert any(
        item["modifier"] == "install" and item["value"] == "pro"
        for item in patched.body["modifiers"]
    )
    records = pc.call("GET", f"{PC_AUDIT}?entityId={spec_id}&limit=10").body
    update_record = next(
        record for record in records if record.get("correlationId") == "corr-9"
    )
    assert update_record["action"] == "updated"
    old_install = next(
        item for item in update_record["oldValues"]["modifiers"] if item["modifier"] == "install"
    )
    new_install = next(
        item for item in update_record["newValues"]["modifiers"] if item["modifier"] == "install"
    )
    assert old_install["value"] == "self"
    assert new_install["value"] == "pro"

    audit_before = int(pc.call("GET", f"{PC_AUDIT}?limit=1000").headers["x-total-count"])
    rejected = _pc_patch(
        f"{PC_SPECS}/{spec_id}",
        {"modifiers": _managed_declaration(install="sneaky")},
    )
    _assert_tmf_error(rejected, 400)
    assert "install" in rejected.body["message"] and "sneaky" in rejected.body["message"]
    assert (
        int(pc.call("GET", f"{PC_AUDIT}?limit=1000").headers["x-total-count"])
        == audit_before
    )

    # draft → test (stale activation later: an active spec-free transition is
    # allowed; first move to test with the current declaration).
    to_test = _pc_patch(f"{PC_SPECS}/{spec_id}", {"lifecycleStatus": "test"})
    assert to_test.status == 200, to_test.body
    events_before = len(pc.published_envelopes())
    assert events_before == 1

    # Retire the archetype on the registry view (no active spec in pc fake? the
    # created spec is in test, so the guard is not involved here — the fake
    # client simply returns the retired view).
    pc.set_archetype_view(
        ArchetypeView(
            code="managed-hardware-service",
            status="retired",
            applicable_modifiers=(
                "siteBound",
                "equipmentOwnership",
                "delivery",
                "buildRequired",
                "billingModel",
                "install",
                "highAvailability",
                "quantitySeat",
            ),
            ponr_milestone="Service activated",
        )
    )
    stale = _pc_patch(f"{PC_SPECS}/{spec_id}", {"lifecycleStatus": "active"})
    _assert_tmf_error(stale, 409)
    assert stale.body["reason"] == "StaleDeclaration"
    assert "managed-hardware-service" in stale.body["message"]
    assert "retired" in stale.body["message"]
    assert pc.call("GET", f"{PC_SPECS}/{spec_id}").body["lifecycleStatus"] == "test"
    assert len(pc.published_envelopes()) == events_before, "no event on a refused activation"

    # Restore the active view and activate: exactly one event.
    pc.set_archetype_view(
        ArchetypeView(
            code="managed-hardware-service",
            status="active",
            applicable_modifiers=(
                "siteBound",
                "equipmentOwnership",
                "delivery",
                "buildRequired",
                "billingModel",
                "install",
                "highAvailability",
                "quantitySeat",
            ),
            ponr_milestone="Service activated",
        )
    )
    activated = _pc_patch(f"{PC_SPECS}/{spec_id}", {"lifecycleStatus": "active"})
    assert activated.status == 200, activated.body
    assert activated.body["lifecycleStatus"] == "active"
    assert len(pc.published_envelopes()) == events_before + 1
    assert (
        pc.published_envelopes()[-1]["type"]
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert pc.published_envelopes()[-1]["subject"] == spec_id
    assert len(_pc_outbox()) == 2, "one outbox row per accepted transition"


def _seed_test_predecessor(family_key: str, family_name: str, declaration: dict[str, Any]) -> str:
    predecessor_id = "6b1c2d3e-0000-4000-8000-00000000a0aa"
    pc.dsql().seed(
        "product_specification",
        [
            {
                "id": predecessor_id,
                "family_key": family_key,
                "family_name": family_name,
                "version_number": 1,
                "name": family_name,
                "description": "Test predecessor.",
                "lifecycle_status": "active",
                "environment": "test",
                "archetype_code": declaration["archetype"],
                "modifiers": declaration["modifiers"],
                "created_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
                "updated_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
            }
        ],
    )
    return predecessor_id


def _promote_active_source_to_test() -> dict[str, Any]:
    created = pc.call(
        "POST",
        PC_PROMOTIONS,
        headers={"Idempotency-Key": "promo-approve-local-1"},
        json_body={
            "sourceVersionId": str(pc.SPEC_ACTIVE_ID),
            "targetEnvironment": "test",
            "reason": "local integration promotion",
        },
    )
    assert created.status == 201, created.body
    request_id = created.body["id"]
    # The contract harnesses share one injected authenticate (the last harness
    # imported owns it), so switch the active caller through service_catalog
    # for the admin approval.
    sc.set_caller(Caller(kind="user", subject="admin-local", roles=("admin",)))
    approved = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/approve",
        headers={"Idempotency-Key": "approve-local-1"},
    )
    sc.set_caller(sc.SERVICE_DESIGNER_CALLER)
    assert approved.status == 200, approved.body
    return approved.body


def test_product_catalog__promotion_rollback__valid_stale_and_fail_closed() -> None:
    """Promotion approval copies the declaration verbatim; rollback restores
    the predecessor; a stale rollback point is 409 StaleDeclaration (state
    unchanged, no event); a registry outage is 503 UpstreamUnavailable."""
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle",
        {"archetype": "managed-hardware-service", "modifiers": _managed_declaration()},
    )
    approved = _promote_active_source_to_test()
    request_id = approved["id"]
    applied_id = approved["appliedVersionId"]
    rollback_point_id = approved["rollbackPointVersionId"]
    applied = pc.call("GET", f"{PC_SPECS}/{applied_id}").body
    assert applied["archetype"] == "managed-hardware-service"
    assert len(applied["modifiers"]) == 8

    # Stale rollback point: install no longer allows ``self``.
    pc.set_modifier_view(
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=("pro", "takeover", "none"),
        )
    )
    events_before = len(pc.published_envelopes())
    stale = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-local-stale"},
        json_body={"reason": "restore previous"},
    )
    _assert_tmf_error(stale, 409)
    assert stale.body["reason"] == "StaleDeclaration"
    assert "install" in stale.body["message"] and "self" in stale.body["message"]
    assert pc.call("GET", f"{PC_PROMOTIONS}/{request_id}").body["state"] == "promoted"
    assert pc.call("GET", f"{PC_SPECS}/{rollback_point_id}").body["lifecycleStatus"] == "retired"
    assert pc.call("GET", f"{PC_SPECS}/{applied_id}").body["lifecycleStatus"] == "active"
    assert len(pc.published_envelopes()) == events_before

    # Registry outage on rollback → 503 naming the registry, unchanged, no event.
    pc.set_registry_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="the archetype and modifier registry is unavailable (timed out)",
        )
    )
    down = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-local-down"},
        json_body={"reason": "restore previous"},
    )
    _assert_tmf_error(down, 503)
    assert down.body["reason"] == "UpstreamUnavailable"
    assert "registry" in down.body["message"].lower()
    assert pc.call("GET", f"{PC_PROMOTIONS}/{request_id}").body["state"] == "promoted"
    assert len(pc.published_envelopes()) == events_before

    # With a valid registry the rollback succeeds and restores the predecessor.
    pc.reset_harness()
    _clear_idempotency_table()
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle",
        {"archetype": "pure-service", "modifiers": _pure_declaration()},
    )
    approved = _promote_active_source_to_test()
    request_id = approved["id"]
    rolled_back = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-local-ok"},
        json_body={"reason": "wrong characteristic default"},
    )
    assert rolled_back.status == 200, rolled_back.body
    assert rolled_back.body["state"] == "rolledBack"
    predecessor_id = rolled_back.body["rollbackPointVersionId"]
    restored = pc.call("GET", f"{PC_SPECS}/{predecessor_id}").body
    assert restored["lifecycleStatus"] == "active"
    assert restored["archetype"] == "pure-service"


# ===========================================================================
# 8. Negative routes (V-2) and legacy rows (V-4/R-3)
# ===========================================================================


def test_archetype_registry__delete_and_put_routes_404_and_write_nothing() -> None:
    """V-2: DELETE/PUT on archetype/modifier and non-GET resolution methods are
    TMF 404; no handler runs, nothing stored/audited/published."""
    archetype_id = _archetype_id("pure-service")
    modifier_id = _modifier_id("install")
    targets = [
        ("DELETE", f"{ARCHETYPES}/{archetype_id}"),
        ("PUT", f"{ARCHETYPES}/{archetype_id}"),
        ("DELETE", ARCHETYPES),
        ("PUT", ARCHETYPES),
        ("DELETE", f"{MODIFIERS}/{modifier_id}"),
        ("PUT", f"{MODIFIERS}/{modifier_id}"),
        ("DELETE", MODIFIERS),
        ("PUT", MODIFIERS),
        ("POST", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("PUT", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("PATCH", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("DELETE", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
    ]
    for method, path in targets:
        result = sc.call(
            method,
            path,
            headers={"Idempotency-Key": "key-negative"},
            json_body={"code": "x", "name": "x"},
        )
        _assert_tmf_error(result, 404)
    assert sc.call("GET", ARCHETYPES).headers["x-total-count"] == "6"
    assert sc.call("GET", MODIFIERS).headers["x-total-count"] == "8"
    assert sc.audit_rows() == []
    assert sc.published_envelopes() == []
    assert _sc_outbox() == []


def test_archetype_registry__audit_entity_type_filters_accept_registry_types() -> None:
    """The audit collection accepts archetype and modifier as entityType
    filters (and rejects an unknown type); written rows carry those types."""
    created = sc.call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "ar-audit-type"},
        json_body=_archetype_body(),
    )
    assert created.status == 201
    modifier = sc.call(
        "POST",
        MODIFIERS,
        headers={"Idempotency-Key": "md-audit-type"},
        json_body=_modifier_body(),
    )
    assert modifier.status == 201
    for entity_type in ("archetype", "modifier"):
        listed = sc.call("GET", f"{AUDIT_RECORDS}?entityType={entity_type}")
        assert listed.status == 200, listed.body
    unknown = sc.call("GET", f"{AUDIT_RECORDS}?entityType=bogusType")
    _assert_tmf_error(unknown, 400)
    assert "entityType" in unknown.body["message"]
    assert {row["entity_type"] for row in sc.audit_rows()} == {"archetype", "modifier"}


def test_archetype_registry__legacy_active_row_reads_without_declaration() -> None:
    """V-4/R-3: an active legacy version (no declaration) reads with 200 and
    no archetype/modifiers keys; the collection still returns it."""
    legacy_id = pc.seed_legacy_spec()
    read = pc.call("GET", f"{PC_SPECS}/{legacy_id}")
    assert read.status == 200, read.body
    assert read.body["lifecycleStatus"] == "active"
    assert "archetype" not in read.body
    assert "modifiers" not in read.body
    listed = pc.call("GET", f"{PC_SPECS}?limit=100")
    assert any(item["id"] == legacy_id for item in listed.body)
    assert listed.headers["x-total-count"] == "5"
