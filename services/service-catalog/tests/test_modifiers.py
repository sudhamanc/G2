"""Unit tests for the service-catalog ``modifier`` definition handlers (task 5.5).

Workflows A/B, modifier side (design › Workflows; › Handlers; › Error model).
Driven through the real ``tmf_handler``-wrapped module handlers over
``RegistryDSQL`` (read-your-write DSQL fake with ``23505`` and transactional
rollback), the fake policy client, the moto idempotency table and a fake
product-catalog client. No AWS.

Covers: closed create/patch payloads (unknown keys, nulls, immutable
``code``/``valueType``), value-domain validation (empty/duplicate/oversized
``allowedValues``, ``minimum > maximum``, domain shape mismatch), the required
``Idempotency-Key`` and replay semantics, fail-closed Cedar
``manageArchetypeRegistry``, canonical-UUID ids, the shared guard-row upsert
first inside the write transaction, ``23505`` → 409 naming the definition, the
F-3 active-archetype condition guard, active-specification guards across
environments, peer failure fail-closed 503 with nothing stored, the
peer-read trigger list, audit + outbox row rules (one event per create/retire,
zero for content edits/rejections), list/get paging/filters/fields, and the
structural retire-never-delete guarantee.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.events import HubPublishError
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from sc_registry_fakedb import RegistryDSQL, RegistryProvider
from service_catalog_principals import (
    ADMIN,
    CATALOG_MANAGER,
    M2M,
    PM,
    SERVICE_DESIGNER,
)

from service_catalog import deps, modifiers, router
from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)

BASE = "/tmf-api/serviceCatalogManagement/v5"
COLLECTION = f"{BASE}/modifier"


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


# --------------------------------------------------------------------------
# Test doubles and fixtures
# --------------------------------------------------------------------------


class FakeCatalog:
    """Injectable product-catalog port returning active declaration views."""

    def __init__(self, specs: tuple[ProductSpecView, ...] = ()) -> None:
        self.specs = specs
        self.fail: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        raise AssertionError("get_product_spec is not used by the modifier handlers")

    def list_active_product_specs(
        self,
        *,
        archetype: str | None,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ProductSpecView, ...]:
        self.calls.append(
            {
                "archetype": archetype,
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.fail is not None:
            raise self.fail
        if archetype is None:
            return self.specs
        return tuple(spec for spec in self.specs if spec.archetype == archetype)


class FakePublisher:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class ModEnv:
    """Drives the modifier handlers directly (the router route is task 5.7)."""

    def __init__(
        self,
        vp: Any,
        set_caller: Callable[[Caller | None], None],
        dsql: RegistryDSQL,
        catalog: FakeCatalog,
    ) -> None:
        self.vp = vp
        self._set_caller = set_caller
        self.dsql = dsql
        self.catalog = catalog

    def as_caller(self, caller: Caller | None) -> None:
        self._set_caller(caller)

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, Any]]:
        full = path if path.startswith("/") else f"{BASE}/{path}"
        event = make_api_event(
            method=method,
            path=full,
            headers=headers,
            body=body,
            query_string=query,
        )
        segments = [s for s in full.split("/") if s]
        base_segments = [s for s in BASE.split("/") if s]
        rest = (
            segments[len(base_segments) :]
            if segments[: len(base_segments)] == base_segments
            else segments
        )
        handler: Callable[[dict[str, Any], Any], dict[str, Any]]
        if rest == ["modifier"] and method == "GET":
            handler = modifiers.list_handler
        elif rest == ["modifier"] and method == "POST":
            handler = modifiers.create_handler
        elif len(rest) == 2 and rest[0] == "modifier" and method in ("GET", "PATCH"):
            handler = modifiers.item_handler
        else:
            handler = router.handler
        result = handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, result["headers"]


@pytest.fixture
def env(moto_table: Any, vp: Any, as_caller: Any) -> ModEnv:
    dsql = RegistryDSQL()
    catalog = FakeCatalog()
    deps.set_provider(RegistryProvider(dsql))
    deps.set_catalog(catalog)
    env = ModEnv(vp, as_caller, dsql, catalog)
    env.as_caller(SERVICE_DESIGNER)
    return env


def _enumerated_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": "warrantyCoverage",
        "name": "Warranty coverage",
        "effect": "Adds warranty coverage",
        "valueType": "enumerated",
        "allowedValues": ["none", "standard", "extended"],
    }
    body.update(overrides)
    return body


def _integer_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": "seatCount",
        "name": "Seat count",
        "effect": "Per-seat provisioning and billing.",
        "valueType": "integer",
        "minimum": 1,
        "maximum": 500,
    }
    body.update(overrides)
    return body


def _seed_modifier(
    dsql: RegistryDSQL,
    *,
    code: str = "install",
    name: str = "Install",
    description: str | None = None,
    effect: str = "Toggles tech dispatch",
    value_type: str = "enumerated",
    allowed_values: list[str] | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
    status: str = "active",
    created_by: str = "sd-sub",
    ts: str = "2026-12-16T10:00:00+00:00",
) -> str:
    modifier_id = str(uuid.uuid4())
    dsql.modifiers.append(
        {
            "id": modifier_id,
            "code": code,
            "name": name,
            "description": description,
            "effect": effect,
            "value_type": value_type,
            "minimum": minimum,
            "maximum": maximum,
            "allowed_values": (
                allowed_values
                if allowed_values is not None
                else (
                    []
                    if value_type == "integer"
                    else ["self", "pro", "takeover", "none"]
                )
            ),
            "status": status,
            "created_by": created_by,
            "created_at": ts,
            "updated_at": ts,
        }
    )
    return modifier_id


def _seed_archetype(
    dsql: RegistryDSQL,
    *,
    code: str = "managed-hardware-service",
    applicable_modifiers: list[str] | None = None,
    status: str = "active",
    variants: list[dict[str, Any]] | None = None,
) -> str:
    archetype_id = str(uuid.uuid4())
    dsql.archetypes.append(
        {
            "id": archetype_id,
            "code": code,
            "name": code,
            "description": None,
            "status": status,
            "pattern_id": str(uuid.uuid4()),
            "ponr_milestone": "Service activated",
            "applicable_modifiers": (
                applicable_modifiers
                if applicable_modifiers is not None
                else ["install"]
            ),
            "created_by": "sd-sub",
            "created_at": "2026-12-16T10:00:00+00:00",
            "updated_at": "2026-12-16T10:00:00+00:00",
        }
    )
    for position, variant in enumerate(variants or []):
        dsql.variants.append(
            {
                "id": str(uuid.uuid4()),
                "archetype_id": archetype_id,
                "position": position,
                "pattern_id": str(uuid.uuid4()),
                "ponr_milestone_override": variant.get("ponr_milestone_override"),
                "condition": variant.get("condition", []),
            }
        )
    return archetype_id


def _active_spec(
    spec_id: str,
    archetype: str,
    declarations: tuple[ModifierDeclarationView, ...],
) -> ProductSpecView:
    return ProductSpecView(
        id=spec_id,
        lifecycle_status="active",
        archetype=archetype,
        modifiers=declarations,
    )


def _body(result: tuple[int, Any, dict[str, Any]]) -> Any:
    return result[1]


def _guard_upsert_indices(dsql: RegistryDSQL) -> list[int]:
    return [
        index
        for index, (sql, _) in enumerate(dsql.executed)
        if "service_catalog_registry_guard" in sql
    ]


# ==========================================================================
# Create — success paths, audit, events, ordering, idempotency
# ==========================================================================


def test_create_enumerated_returns_201_location_and_persists(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    body = _body(result)
    assert uuid.UUID(body["id"])
    assert body["@type"] == "Modifier"
    assert body["href"] == f"{COLLECTION}/{body['id']}"
    assert body["code"] == "warrantyCoverage"
    assert body["name"] == "Warranty coverage"
    assert body["effect"] == "Adds warranty coverage"
    assert body["valueType"] == "enumerated"
    assert body["allowedValues"] == ["none", "standard", "extended"]
    assert body["status"] == "active"
    assert "minimum" not in body
    assert "maximum" not in body
    assert result[2]["location"] == body["href"]
    assert len(env.dsql.modifiers) == 1
    assert env.dsql.modifiers[0]["created_by"] == "sd-sub"
    # The create transaction upserted the shared guard row once.
    assert env.dsql.guard == {"archetype-registry": 1}


def test_create_integer_returns_201_with_bounds(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _integer_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    body = _body(result)
    assert body["code"] == "seatCount"
    assert body["valueType"] == "integer"
    assert body["minimum"] == 1
    assert body["maximum"] == 500
    assert "allowedValues" not in body
    assert body["status"] == "active"


def test_create_writes_exactly_one_event_and_one_audit(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-create"},
    )
    assert result[0] == 201
    body = _body(result)
    assert len(env.dsql.outbox) == 1
    row = env.dsql.outbox[0]
    assert row["event_type"] == "ModifierStateChangeEvent"
    envelope = row["payload"]
    assert envelope["type"] == "galaxy.service-catalog.ModifierStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["subject"] == body["id"]
    assert envelope["correlationid"] == "corr-create"
    assert "orderid" not in envelope
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["event"] == {
        "modifier": {
            "id": body["id"],
            "code": "warrantyCoverage",
            "name": "Warranty coverage",
            "status": "active",
        }
    }
    assert len(env.dsql.audit_records) == 1
    audit = env.dsql.audit_records[0]
    assert audit["entity_type"] == "modifier"
    assert audit["entity_id"] == body["id"]
    assert audit["action"] == "created"
    assert audit["environment"] == "dev"
    assert audit["actor_id"] == "sd-sub"
    assert audit["actor_type"] == "human"
    assert audit["correlation_id"] == "corr-create"
    assert audit["new_values"]["code"] == "warrantyCoverage"
    assert audit["new_values"]["valueType"] == "enumerated"
    assert audit["new_values"]["allowedValues"] == ["none", "standard", "extended"]


def test_create_upserts_guard_row_first_inside_the_transaction(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    guard_indices = _guard_upsert_indices(env.dsql)
    assert len(guard_indices) == 1
    guard_index = guard_indices[0]
    assert env.dsql.executed[guard_index][1] == ("archetype-registry",)
    assert "ON CONFLICT (guard_key) DO UPDATE" in env.dsql.executed[guard_index][0]
    modifier_indices = [
        index
        for index, (sql, _) in enumerate(env.dsql.executed)
        if "service_catalog_modifier" in sql
    ]
    assert modifier_indices
    assert guard_index < min(modifier_indices)
    # Nothing registry-related ran before the guard upsert.
    for sql, _ in env.dsql.executed[:guard_index]:
        assert "service_catalog_" not in sql


def test_create_missing_idempotency_key_400_missing_idempotency_key(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call("POST", COLLECTION, _enumerated_body())
    assert result[0] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"
    assert env.dsql.modifiers == []
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_create_idempotency_replay_returns_original_and_single_definition(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    body = _enumerated_body()
    headers = {"Idempotency-Key": "key-1"}
    first = env.call("POST", COLLECTION, body, headers=headers)
    second = env.call("POST", COLLECTION, body, headers=headers)
    assert first[0] == second[0] == 201
    assert _body(first)["id"] == _body(second)["id"]
    assert len(env.dsql.modifiers) == 1
    assert len(env.dsql.outbox) == 1
    assert len(env.dsql.audit_records) == 1


def test_create_failed_command_does_not_consume_idempotency_key(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    headers = {"Idempotency-Key": "key-retry"}
    bad = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(allowedValues=["self", "self"]),
        headers=headers,
    )
    assert bad[0] == 400
    assert env.dsql.modifiers == []
    good = env.call("POST", COLLECTION, _enumerated_body(), headers=headers)
    assert good[0] == 201
    assert len(env.dsql.modifiers) == 1


def test_create_duplicate_code_different_key_409_naming_existing_definition(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    first = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert first[0] == 201
    second = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(name="Another name"),
        headers={"Idempotency-Key": "key-2"},
    )
    assert second[0] == 409
    conflict = _body(second)
    assert conflict["reason"] == "StateConflict"
    assert "warrantyCoverage" in conflict["message"]
    assert len(env.dsql.modifiers) == 1
    assert len(env.dsql.outbox) == 1
    assert len(env.dsql.audit_records) == 1
    # The failed insert (and its guard upsert) rolled back.
    assert env.dsql.guard == {"archetype-registry": 1}


def test_create_cedar_deny_403_nothing_stored(env: ModEnv) -> None:
    env.as_caller(CATALOG_MANAGER)
    env.vp.decision = "EXPLICIT_DENY"
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 403
    assert _body(result)["reason"] == "Forbidden"
    assert env.dsql.modifiers == []
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}
    assert env.vp.calls[-1]["action"]["actionId"] == "manageArchetypeRegistry"
    assert env.vp.calls[-1]["resource"]["entityType"] == "ArchetypeRegistryResource"


def test_create_vp_outage_503_policy_service_unavailable(env: ModEnv) -> None:
    env.as_caller(ADMIN)
    env.vp.raises = RuntimeError("VP unavailable")
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert env.dsql.modifiers == []
    assert env.dsql.outbox == []
    assert env.dsql.guard == {}


def test_create_requires_authentication_401() -> None:
    fake = RegistryDSQL()
    deps.set_provider(RegistryProvider(fake))
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        body=_enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    result = modifiers.create_handler(event, None)
    assert result["statusCode"] == 401
    assert json.loads(result["body"])["reason"]
    assert fake.modifiers == []


def test_reads_require_authentication_401() -> None:
    fake = RegistryDSQL()
    deps.set_provider(RegistryProvider(fake))
    listed = modifiers.list_handler(make_api_event(method="GET", path=COLLECTION), None)
    assert listed["statusCode"] == 401
    fetched = modifiers.item_handler(
        make_api_event(method="GET", path=_item(str(uuid.uuid4()))), None
    )
    assert fetched["statusCode"] == 401


def test_create_guard_upsert_rolls_back_when_insert_conflicts(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert env.dsql.guard == {"archetype-registry": 1}
    env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-2"},
    )
    # The second attempt's guard increment was rolled back with the insert.
    assert env.dsql.guard == {"archetype-registry": 1}


# ==========================================================================
# Create — closed payload and value-domain validation
# ==========================================================================


@pytest.mark.parametrize(
    "key",
    ["status", "id", "href", "created_by", "createdAt", "updatedAt", "bogus"],
)
def test_create_closed_payload_rejects_unknown_keys_naming_the_key(
    env: ModEnv, key: str
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(**{key: "x"}),
        headers={"Idempotency-Key": f"key-{key}"},
    )
    assert result[0] == 400
    assert key in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []
    assert env.dsql.outbox == []


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (_enumerated_body(description=None), "description"),
        (_enumerated_body(name=None), "name"),
        (_integer_body(minimum=None), "minimum"),
    ],
)
def test_create_rejects_null_values_naming_the_field(
    env: ModEnv, body: dict[str, Any], field: str
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST", COLLECTION, body, headers={"Idempotency-Key": f"key-{field}"}
    )
    assert result[0] == 400
    assert field in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


@pytest.mark.parametrize(
    ("spec", "field"),
    [
        (
            {
                "name": "Effect",
                "effect": "e",
                "valueType": "enumerated",
                "allowedValues": ["a"],
            },
            "code",
        ),
        (
            {
                "code": "c",
                "effect": "e",
                "valueType": "enumerated",
                "allowedValues": ["a"],
            },
            "name",
        ),
        (
            {
                "code": "c",
                "name": "N",
                "valueType": "enumerated",
                "allowedValues": ["a"],
            },
            "effect",
        ),
        ({"code": "c", "name": "N", "effect": "e"}, "valueType"),
        (
            {"code": "c", "name": "N", "effect": "e", "valueType": "enumerated"},
            "allowedValues",
        ),
        (
            {
                "code": "c",
                "name": "N",
                "effect": "e",
                "valueType": "integer",
                "minimum": 1,
            },
            "maximum",
        ),
        (
            {
                "code": "c",
                "name": "N",
                "effect": "e",
                "valueType": "integer",
                "maximum": 2,
            },
            "minimum",
        ),
    ],
)
def test_create_missing_required_field_is_400_naming_it(
    env: ModEnv, spec: dict[str, Any], field: str
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST", COLLECTION, spec, headers={"Idempotency-Key": f"key-{field}"}
    )
    assert result[0] == 400, field
    assert field in (_body(result)["message"] or ""), field
    assert env.dsql.modifiers == []


def test_create_invalid_value_type_400_naming_value_type(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(valueType="decimal"),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "valueType" in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []
    assert env.dsql.guard == {}


@pytest.mark.parametrize(
    "code",
    [
        "WarrantyCoverage",
        "warranty-coverage",
        "warranty_coverage",
        "1warranty",
        "warranty coverage",
        "a" * 65,
        "warranty\u043a\u043e\u0434",
    ],
)
def test_create_code_pattern_pin_rejects_invalid_codes(env: ModEnv, code: str) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(code=code),
        headers={"Idempotency-Key": f"key-{code}"},
    )
    assert result[0] == 400, code
    assert "code" in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


def test_create_code_pattern_pin_accepts_valid_camelcase_codes(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    for code in ("c", "install", "warrantyCoverage", "a" + "B" * 63):
        result = env.call(
            "POST",
            COLLECTION,
            _enumerated_body(code=code),
            headers={"Idempotency-Key": f"key-{code}"},
        )
        assert result[0] == 201, code
    assert len(env.dsql.modifiers) == 4


def test_create_enumerated_empty_allowed_values_400_naming_allowed_values(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(allowedValues=[]),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "allowedValues" in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []
    assert env.dsql.guard == {}


def test_create_enumerated_duplicate_allowed_values_400_naming_allowed_values(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(allowedValues=["self", "self"]),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "allowedValues" in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


def test_create_enumerated_allowed_values_caps_and_item_bounds(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    too_many = [f"v{index}" for index in range(51)]
    overlong = ["a" * 65]
    empty_item = [""]
    for index, values in enumerate((too_many, overlong, empty_item)):
        result = env.call(
            "POST",
            COLLECTION,
            _enumerated_body(allowedValues=values),
            headers={"Idempotency-Key": f"key-{index}"},
        )
        assert result[0] == 400, values
        assert "allowedValues" in (_body(result)["message"] or ""), values
    assert env.dsql.modifiers == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("minimum", 1), ("maximum", 10)],
)
def test_create_enumerated_domain_field_mismatch_400_naming_field(
    env: ModEnv, field: str, value: int
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(**{field: value}),
        headers={"Idempotency-Key": f"key-{field}"},
    )
    assert result[0] == 400
    assert field in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


def test_create_integer_allowed_values_field_mismatch_400_naming_field(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _integer_body(allowedValues=["self"]),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "allowedValues" in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


def test_create_integer_minimum_above_maximum_400_naming_domain(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _integer_body(minimum=10, maximum=5),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    message = _body(result)["message"] or ""
    assert "minimum" in message and "maximum" in message
    assert env.dsql.modifiers == []
    assert env.dsql.guard == {}


def test_create_integer_equal_bounds_is_accepted(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _integer_body(minimum=5, maximum=5),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    body = _body(result)
    assert body["minimum"] == body["maximum"] == 5


@pytest.mark.parametrize(
    ("field", "value"),
    [("minimum", "1"), ("minimum", True), ("maximum", "5"), ("maximum", False)],
)
def test_create_integer_strict_bounds_reject_non_integers(
    env: ModEnv, field: str, value: Any
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _integer_body(**{field: value}),
        headers={"Idempotency-Key": f"key-{field}-{value}"},
    )
    assert result[0] == 400
    assert field in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"name": ""}, "name"),
        ({"name": "n" * 257}, "name"),
        ({"effect": ""}, "effect"),
        ({"effect": "e" * 2001}, "effect"),
        ({"description": "d" * 2001}, "description"),
    ],
)
def test_create_string_length_bounds_400_naming_field(
    env: ModEnv, overrides: dict[str, Any], field: str
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(**overrides),
        headers={"Idempotency-Key": f"key-{field}"},
    )
    assert result[0] == 400
    assert field in (_body(result)["message"] or "")
    assert env.dsql.modifiers == []


def test_create_publish_failure_is_absorbed_and_request_succeeds(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    deps.set_publisher(FakePublisher(raises=HubPublishError(503, "hub unavailable")))
    result = env.call(
        "POST",
        COLLECTION,
        _enumerated_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    assert len(env.dsql.modifiers) == 1
    assert len(env.dsql.outbox) == 1


# ==========================================================================
# Patch — content edits, state rules, retirement, idempotency
# ==========================================================================


def test_patch_content_edit_skips_peer_read_and_publishes_no_event(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, description="Old description")
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {
            "name": "Installation",
            "description": "New description",
            "effect": "Selects the install mode",
        },
        headers={"X-Correlation-Id": "corr-edit"},
    )
    assert result[0] == 200
    body = _body(result)
    assert body["code"] == "install"
    assert body["valueType"] == "enumerated"
    assert body["name"] == "Installation"
    assert body["description"] == "New description"
    assert body["effect"] == "Selects the install mode"
    assert body["allowedValues"] == ["self", "pro", "takeover", "none"]
    assert env.catalog.calls == []
    assert env.dsql.outbox == []
    assert len(env.dsql.audit_records) == 1
    audit = env.dsql.audit_records[0]
    assert audit["entity_type"] == "modifier"
    assert audit["action"] == "updated"
    assert audit["environment"] == "dev"
    assert audit["actor_id"] == "sd-sub"
    assert audit["correlation_id"] == "corr-edit"
    assert audit["old_values"] == {
        "name": "Install",
        "description": "Old description",
        "effect": "Toggles tech dispatch",
    }
    assert audit["new_values"] == {
        "name": "Installation",
        "description": "New description",
        "effect": "Selects the install mode",
    }
    assert env.dsql.guard == {"archetype-registry": 1}


def test_patch_content_edit_succeeds_even_when_peer_would_fail(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    env.catalog.fail = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="product-catalog is unavailable (timed out)",
    )
    result = env.call("PATCH", _item(modifier_id), {"name": "Installation"})
    assert result[0] == 200
    assert env.catalog.calls == []
    assert _body(result)["name"] == "Installation"


def test_patch_same_status_reapplication_is_200_noop_no_event_no_audit(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, status="active")
    result = env.call("PATCH", _item(modifier_id), {"status": "active"})
    assert result[0] == 200
    assert _body(result)["status"] == "active"
    assert env.catalog.calls == []
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []


def test_patch_same_status_content_edit_applies_without_event(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, status="retired")
    result = env.call(
        "PATCH", _item(modifier_id), {"name": "Retired name", "status": "retired"}
    )
    assert result[0] == 200
    body = _body(result)
    assert body["status"] == "retired"
    assert body["name"] == "Retired name"
    assert env.dsql.outbox == []
    assert len(env.dsql.audit_records) == 1
    assert env.dsql.audit_records[0]["action"] == "updated"


def test_patch_domain_edit_forwards_peer_read_with_token_and_correlation(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "pro", "takeover"]},
        headers={
            "Authorization": "Bearer forwarded-token",
            "X-Correlation-Id": "corr-domain",
            "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        },
    )
    assert result[0] == 200
    assert _body(result)["allowedValues"] == ["self", "pro", "takeover"]
    assert len(env.catalog.calls) == 1
    call = env.catalog.calls[0]
    assert call["archetype"] is None
    assert call["authorization"] == "Bearer forwarded-token"
    assert call["correlation_id"] == "corr-domain"
    assert call["traceparent"] == (
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    )
    assert env.dsql.outbox == []
    assert len(env.dsql.audit_records) == 1
    audit = env.dsql.audit_records[0]
    assert audit["action"] == "updated"
    assert audit["correlation_id"] == "corr-domain"
    assert audit["old_values"] == {"allowedValues": ["self", "pro", "takeover", "none"]}
    assert audit["new_values"] == {"allowedValues": ["self", "pro", "takeover"]}
    assert env.dsql.guard == {"archetype-registry": 1}


def test_patch_integer_bound_single_edit_combines_with_stored_bound(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    env.catalog.specs = ()
    result = env.call("PATCH", _item(modifier_id), {"maximum": 500})
    assert result[0] == 200
    body = _body(result)
    assert body["minimum"] == 1
    assert body["maximum"] == 500
    assert env.catalog.calls[0]["archetype"] is None
    audit = env.dsql.audit_records[0]
    assert audit["old_values"] == {"maximum": 10000}
    assert audit["new_values"] == {"maximum": 500}
    assert env.dsql.outbox == []


def test_patch_integer_minimum_edit_audits_prior_and_new_value(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    result = env.call("PATCH", _item(modifier_id), {"minimum": 5})
    assert result[0] == 200
    body = _body(result)
    assert body["minimum"] == 5
    assert body["maximum"] == 10000
    audit = env.dsql.audit_records[0]
    assert audit["old_values"] == {"minimum": 1}
    assert audit["new_values"] == {"minimum": 5}


def test_patch_domain_edit_ignores_legacy_spec_without_declaration(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    legacy = ProductSpecView(
        id=str(uuid.uuid4()),
        lifecycle_status="active",
        archetype=None,
        modifiers=(),
    )
    env.catalog.specs = (legacy,)
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "pro", "takeover"]},
    )
    assert result[0] == 200
    assert _body(result)["allowedValues"] == ["self", "pro", "takeover"]


def test_patch_retirement_200_one_event_one_audit_and_stays_readable(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"status": "retired"},
        headers={"X-Correlation-Id": "corr-retire"},
    )
    assert result[0] == 200
    body = _body(result)
    assert body["status"] == "retired"
    assert env.dsql.modifiers[0]["status"] == "retired"
    assert env.catalog.calls[0]["archetype"] is None
    assert len(env.dsql.outbox) == 1
    envelope = env.dsql.outbox[0]["payload"]
    assert envelope["type"] == "galaxy.service-catalog.ModifierStateChangeEvent"
    assert envelope["subject"] == modifier_id
    assert envelope["correlationid"] == "corr-retire"
    assert "orderid" not in envelope
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["event"] == {
        "modifier": {
            "id": modifier_id,
            "code": "install",
            "name": "Install",
            "status": "retired",
        }
    }
    assert len(env.dsql.audit_records) == 1
    audit = env.dsql.audit_records[0]
    assert audit["action"] == "lifecycleTransition"
    assert audit["old_values"] == {"status": "active"}
    assert audit["new_values"] == {"status": "retired"}
    assert env.dsql.guard == {"archetype-registry": 1}

    # Still readable and present in the unfiltered collection.
    fetched = env.call("GET", _item(modifier_id))
    assert fetched[0] == 200
    assert _body(fetched)["status"] == "retired"
    unfiltered = env.call("GET", COLLECTION)
    assert unfiltered[0] == 200
    assert [item["code"] for item in _body(unfiltered)] == ["install"]
    retired_only = env.call("GET", COLLECTION, query="status=retired")
    assert retired_only[2]["x-total-count"] == "1"
    active_only = env.call("GET", COLLECTION, query="status=active")
    assert active_only[2]["x-total-count"] == "0"
    assert _body(active_only) == []


def test_patch_retirement_replay_same_key_emits_no_second_event(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    headers = {"Idempotency-Key": "retire-key-1"}
    first = env.call(
        "PATCH", _item(modifier_id), {"status": "retired"}, headers=headers
    )
    second = env.call(
        "PATCH", _item(modifier_id), {"status": "retired"}, headers=headers
    )
    assert first[0] == second[0] == 200
    assert _body(first)["status"] == _body(second)["status"] == "retired"
    assert len(env.dsql.outbox) == 1
    assert len(env.dsql.audit_records) == 1


def test_patch_reactivation_retired_to_active_409_state_unchanged(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, status="retired")
    result = env.call("PATCH", _item(modifier_id), {"status": "active"})
    assert result[0] == 409
    conflict = _body(result)
    assert conflict["reason"] == "StateConflict"
    assert "Modifier 'install'" in conflict["message"]
    assert "retired" in conflict["message"]
    assert env.dsql.modifiers[0]["status"] == "retired"
    assert env.catalog.calls == []
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_guard_row_upsert_is_first_in_write_transaction(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call("PATCH", _item(modifier_id), {"name": "Installation"})
    assert result[0] == 200
    guard_indices = _guard_upsert_indices(env.dsql)
    assert len(guard_indices) == 1
    guard_index = guard_indices[0]
    assert env.dsql.executed[guard_index][1] == ("archetype-registry",)
    updates = [
        index
        for index, (sql, _) in enumerate(env.dsql.executed)
        if sql.startswith("UPDATE service_catalog_modifier")
    ]
    assert updates and guard_index < updates[0]
    # Only read-only statements (authorize directory lookup + pre-flight load)
    # ran before the write transaction's guard upsert.
    for sql, _ in env.dsql.executed[:guard_index]:
        assert sql.lstrip().upper().startswith("SELECT"), sql


# ==========================================================================
# Patch — payload validation and request-shape faults
# ==========================================================================


def test_patch_immutable_code_and_value_type_400_naming_key(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    for patch in ({"code": "newCode"}, {"valueType": "integer"}):
        result = env.call("PATCH", _item(modifier_id), patch)
        assert result[0] == 400, patch
        message = _body(result)["message"] or ""
        assert "immutable" in message
        assert next(iter(patch)) in message
    stored = env.dsql.modifiers[0]
    assert stored["code"] == "install"
    assert stored["value_type"] == "enumerated"
    assert env.catalog.calls == []
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_unknown_key_400_names_key_before_load(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call("PATCH", _item(modifier_id), {"bogus": "x"})
    assert result[0] == 400
    assert "bogus" in (_body(result)["message"] or "")
    # A payload fault precedes the lookup: unknown id + unknown key → 400.
    unknown = env.call("PATCH", _item(str(uuid.uuid4())), {"bogus": "x"})
    assert unknown[0] == 400
    assert "bogus" in (_body(unknown)["message"] or "")
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


@pytest.mark.parametrize("key", ["name", "description", "effect", "status"])
def test_patch_null_value_400_names_key(env: ModEnv, key: str) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call("PATCH", _item(modifier_id), {key: None})
    assert result[0] == 400
    message = _body(result)["message"] or ""
    assert key in message
    assert "null" in message
    assert env.dsql.modifiers[0]["name"] == "Install"
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_non_uuid_id_is_404_before_payload_parse(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call("PATCH", _item("not-a-uuid"), {"bogus": "x"})
    assert result[0] == 404
    assert env.vp.calls  # authorize ran before the id check


def test_patch_unknown_uuid_is_404(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    result = env.call("PATCH", _item(str(uuid.uuid4())), {"name": "X"})
    assert result[0] == 404
    assert env.dsql.guard == {}


def test_patch_invalid_fields_query_is_400_before_change(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    for query in ("fields=bogus", "fields=allowedValues.x", "fields="):
        result = env.call("PATCH", _item(modifier_id), {"name": "Changed"}, query=query)
        assert result[0] == 400, query
    assert env.dsql.modifiers[0]["name"] == "Install"
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_invalid_status_value_400(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call("PATCH", _item(modifier_id), {"status": "draft"})
    assert result[0] == 400
    assert "status" in (_body(result)["message"] or "")
    assert env.dsql.modifiers[0]["status"] == "active"
    assert env.dsql.audit_records == []


@pytest.mark.parametrize(
    "allowed_values",
    [["self", "self"], []],
)
def test_patch_invalid_allowed_values_400_naming_allowed_values(
    env: ModEnv, allowed_values: list[str]
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call("PATCH", _item(modifier_id), {"allowedValues": allowed_values})
    assert result[0] == 400
    assert "allowedValues" in (_body(result)["message"] or "")
    assert env.catalog.calls == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_domain_shape_mismatch_400_naming_field(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    enumerated_id = _seed_modifier(env.dsql, code="install")
    integer_id = _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    result = env.call("PATCH", _item(enumerated_id), {"minimum": 1})
    assert result[0] == 400
    assert "minimum" in (_body(result)["message"] or "")
    result = env.call("PATCH", _item(enumerated_id), {"maximum": 10})
    assert result[0] == 400
    assert "maximum" in (_body(result)["message"] or "")
    result = env.call("PATCH", _item(integer_id), {"allowedValues": ["a"]})
    assert result[0] == 400
    assert "allowedValues" in (_body(result)["message"] or "")
    assert env.catalog.calls == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_integer_bounds_invalid_after_combining_with_stored_bound(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=500,
    )
    # Both present, minimum above maximum.
    result = env.call("PATCH", _item(modifier_id), {"minimum": 10, "maximum": 5})
    assert result[0] == 400
    message = _body(result)["message"] or ""
    assert "minimum" in message and "maximum" in message
    # Single new minimum above the stored maximum.
    result = env.call("PATCH", _item(modifier_id), {"minimum": 600})
    assert result[0] == 400
    assert "minimum" in (_body(result)["message"] or "")
    stored = env.dsql.modifiers[0]
    assert stored["minimum"] == 1 and stored["maximum"] == 500
    assert env.catalog.calls == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_cedar_deny_403_before_load_and_vp_outage_503(env: ModEnv) -> None:
    env.as_caller(CATALOG_MANAGER)
    modifier_id = _seed_modifier(env.dsql)
    env.vp.decision = "EXPLICIT_DENY"
    denied = env.call("PATCH", _item(modifier_id), {"name": "X"})
    assert denied[0] == 403
    assert _body(denied)["reason"] == "Forbidden"
    assert env.dsql.modifiers[0]["name"] == "Install"
    assert env.dsql.audit_records == []
    env.as_caller(ADMIN)
    env.vp.raises = RuntimeError("VP unavailable")
    outage = env.call("PATCH", _item(modifier_id), {"name": "X"})
    assert outage[0] == 503
    assert _body(outage)["reason"] == "PolicyServiceUnavailable"
    assert env.dsql.modifiers[0]["name"] == "Install"
    assert env.dsql.guard == {}


def test_patch_response_projects_fields_allow_list(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql)
    result = env.call(
        "PATCH", _item(modifier_id), {"name": "Installation"}, query="fields=name"
    )
    assert result[0] == 200
    assert set(_body(result)) == {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "effect",
        "valueType",
        "status",
        "allowedValues",
    }


# ==========================================================================
# Patch — guards: active archetype conditions (F-3), active specs, retirement
# ==========================================================================


def test_patch_f3_removing_value_used_by_active_archetype_condition_409(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    _seed_archetype(
        env.dsql,
        code="managed-hardware-service",
        applicable_modifiers=["install"],
        variants=[{"condition": [{"modifier": "install", "value": "pro"}]}],
    )
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "takeover", "none"]},
    )
    assert result[0] == 409
    conflict = _body(result)
    assert conflict["reason"] == "StateConflict"
    message = conflict["message"]
    assert "managed-hardware-service" in message
    assert "install" in message
    assert "pro" in message
    assert env.dsql.modifiers[0]["allowed_values"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert len(env.catalog.calls) == 1
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_f3_removing_unused_allowed_value_succeeds_200(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    _seed_archetype(
        env.dsql,
        code="managed-hardware-service",
        applicable_modifiers=["install"],
        variants=[{"condition": [{"modifier": "install", "value": "pro"}]}],
    )
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "pro", "takeover"]},
    )
    assert result[0] == 200
    body = _body(result)
    assert body["allowedValues"] == ["self", "pro", "takeover"]
    assert env.dsql.modifiers[0]["allowed_values"] == ["self", "pro", "takeover"]
    assert len(env.catalog.calls) == 1
    assert env.dsql.outbox == []
    assert len(env.dsql.audit_records) == 1
    assert env.dsql.audit_records[0]["action"] == "updated"
    assert env.dsql.guard == {"archetype-registry": 1}


def test_patch_domain_edit_invalidating_active_spec_409_naming_version(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    _seed_archetype(
        env.dsql,
        code="managed-hardware-service",
        applicable_modifiers=["install"],
    )
    spec_id = str(uuid.uuid4())
    env.catalog.specs = (
        _active_spec(
            spec_id,
            "managed-hardware-service",
            (ModifierDeclarationView(modifier="install", value="pro"),),
        ),
    )
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "takeover", "none"]},
    )
    assert result[0] == 409
    conflict = _body(result)
    assert conflict["reason"] == "StateConflict"
    assert spec_id in conflict["message"]
    assert "install" in conflict["message"]
    assert env.dsql.modifiers[0]["allowed_values"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_integer_bound_edit_invalidating_active_spec_409_naming_version(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    _seed_archetype(
        env.dsql,
        code="dedicated-connectivity",
        applicable_modifiers=["quantitySeat"],
    )
    spec_id = str(uuid.uuid4())
    env.catalog.specs = (
        _active_spec(
            spec_id,
            "dedicated-connectivity",
            (ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=50),),
        ),
    )
    result = env.call("PATCH", _item(modifier_id), {"maximum": 10})
    assert result[0] == 409
    conflict = _body(result)
    assert conflict["reason"] == "StateConflict"
    assert spec_id in conflict["message"]
    assert env.dsql.modifiers[0]["maximum"] == 10000
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_domain_edit_with_active_specs_still_valid_succeeds(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    _seed_archetype(
        env.dsql,
        code="managed-hardware-service",
        applicable_modifiers=["install"],
    )
    spec_id = str(uuid.uuid4())
    env.catalog.specs = (
        _active_spec(
            spec_id,
            "managed-hardware-service",
            (ModifierDeclarationView(modifier="install", value="pro"),),
        ),
    )
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "pro", "takeover"]},
    )
    assert result[0] == 200
    assert _body(result)["allowedValues"] == ["self", "pro", "takeover"]
    assert len(env.catalog.calls) == 1


def test_patch_retirement_referenced_by_active_archetype_409_naming_archetype(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    _seed_archetype(
        env.dsql,
        code="managed-hardware-service",
        applicable_modifiers=["install"],
    )
    result = env.call("PATCH", _item(modifier_id), {"status": "retired"})
    assert result[0] == 409
    conflict = _body(result)
    assert conflict["reason"] == "StateConflict"
    assert "managed-hardware-service" in conflict["message"]
    assert "install" in conflict["message"]
    assert env.dsql.modifiers[0]["status"] == "active"
    assert len(env.catalog.calls) == 1
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_retirement_invalidating_active_spec_409_naming_version(
    env: ModEnv,
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    # The local archetype guard is absent: no active archetype applies install,
    # so the peer declaration check must refuse the retirement.
    spec_id = str(uuid.uuid4())
    env.catalog.specs = (
        _active_spec(
            spec_id,
            "managed-hardware-service",
            (ModifierDeclarationView(modifier="install", value="pro"),),
        ),
    )
    result = env.call("PATCH", _item(modifier_id), {"status": "retired"})
    assert result[0] == 409
    assert spec_id in (_body(result)["message"] or "")
    assert env.dsql.modifiers[0]["status"] == "active"
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


@pytest.mark.parametrize(
    "failure",
    [
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (timed out)",
        ),
        TimeoutError("read timed out"),
        TmfApiError(TmfErrorKind.VALIDATION, message="unexpected peer error"),
    ],
)
def test_patch_domain_edit_peer_failure_503_nothing_stored(
    env: ModEnv, failure: Exception
) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    env.catalog.fail = failure
    result = env.call(
        "PATCH",
        _item(modifier_id),
        {"allowedValues": ["self", "pro", "takeover"]},
    )
    assert result[0] == 503
    error = _body(result)
    assert error["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in error["message"]
    assert env.dsql.modifiers[0]["allowed_values"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


def test_patch_retirement_peer_failure_503_nothing_stored(env: ModEnv) -> None:
    env.as_caller(SERVICE_DESIGNER)
    modifier_id = _seed_modifier(env.dsql, code="install")
    env.catalog.fail = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="product-catalog is unavailable (upstream status 5xx)",
    )
    result = env.call("PATCH", _item(modifier_id), {"status": "retired"})
    assert result[0] == 503
    assert _body(result)["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in (_body(result)["message"] or "")
    assert env.dsql.modifiers[0]["status"] == "active"
    assert env.dsql.outbox == []
    assert env.dsql.audit_records == []
    assert env.dsql.guard == {}


# ==========================================================================
# Reads — list and get (auth-only, no Cedar call)
# ==========================================================================


def _seed_three(dsql: RegistryDSQL) -> None:
    _seed_modifier(
        dsql,
        code="install",
        name="Install",
        ts="2026-12-16T10:00:00+00:00",
    )
    _seed_modifier(
        dsql,
        code="delivery",
        name="Delivery",
        allowed_values=["onNet", "offNet", "partner", "external"],
        ts="2026-12-16T10:00:01+00:00",
    )
    _seed_modifier(
        dsql,
        code="siteBound",
        name="Site-bound",
        allowed_values=["yes", "no"],
        status="retired",
        ts="2026-12-16T10:00:02+00:00",
    )


def test_list_returns_paging_headers_and_filters(env: ModEnv) -> None:
    env.as_caller(PM)
    _seed_three(env.dsql)
    result = env.call("GET", COLLECTION)
    assert result[0] == 200
    assert result[2]["x-total-count"] == "3"
    assert result[2]["x-result-count"] == "3"
    assert {item["code"] for item in _body(result)} == {
        "install",
        "delivery",
        "siteBound",
    }
    active = env.call("GET", COLLECTION, query="status=active")
    assert active[2]["x-total-count"] == "2"
    assert {item["code"] for item in _body(active)} == {"install", "delivery"}
    retired = env.call("GET", COLLECTION, query="status=retired")
    assert retired[2]["x-total-count"] == "1"
    assert _body(retired)[0]["code"] == "siteBound"
    by_code = env.call("GET", COLLECTION, query="code=install")
    assert by_code[2]["x-total-count"] == "1"
    assert _body(by_code)[0]["code"] == "install"
    combined = env.call("GET", COLLECTION, query="status=active&code=delivery")
    assert combined[2]["x-total-count"] == "1"
    assert _body(combined)[0]["code"] == "delivery"
    unknown = env.call("GET", COLLECTION, query="code=ghost")
    assert unknown[0] == 200
    assert unknown[2]["x-total-count"] == "0"
    assert _body(unknown) == []
    assert env.vp.calls == []


def test_list_paging_slices_and_headers(env: ModEnv) -> None:
    env.as_caller(PM)
    _seed_three(env.dsql)
    page = env.call("GET", COLLECTION, query="offset=0&limit=2")
    assert page[0] == 200
    assert page[2]["x-total-count"] == "3"
    assert page[2]["x-result-count"] == "2"
    assert len(_body(page)) == 2
    second = env.call("GET", COLLECTION, query="offset=2&limit=2")
    assert second[2]["x-total-count"] == "3"
    assert second[2]["x-result-count"] == "1"
    assert len(_body(second)) == 1


@pytest.mark.parametrize(
    ("query", "needle"),
    [
        ("status=archived", "status"),
        ("status=", "status"),
        ("code=", "code"),
        ("code=" + "a" * 65, "code"),
    ],
)
def test_list_invalid_filters_400_naming_parameter(
    env: ModEnv, query: str, needle: str
) -> None:
    env.as_caller(PM)
    _seed_three(env.dsql)
    result = env.call("GET", COLLECTION, query=query)
    assert result[0] == 400, query
    assert needle in (_body(result)["message"] or ""), query


@pytest.mark.parametrize(
    ("query", "needle"),
    [
        ("offset=-1", "offset"),
        ("offset=abc", "offset"),
        ("limit=0", "limit"),
        ("limit=1001", "limit"),
        ("limit=abc", "limit"),
    ],
)
def test_list_invalid_paging_400(env: ModEnv, query: str, needle: str) -> None:
    env.as_caller(PM)
    _seed_three(env.dsql)
    result = env.call("GET", COLLECTION, query=query)
    assert result[0] == 400, query
    assert needle in (_body(result)["message"] or ""), query


def test_list_fields_projection_and_unknown_field_400(env: ModEnv) -> None:
    env.as_caller(PM)
    install_id = _seed_modifier(env.dsql, code="install")
    _seed_modifier(
        env.dsql,
        code="quantitySeat",
        name="Quantity / seat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    result = env.call("GET", COLLECTION, query="fields=name")
    assert result[0] == 200
    by_code = {item["code"]: item for item in _body(result)}
    assert set(by_code["install"]) == {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "effect",
        "valueType",
        "status",
        "allowedValues",
    }
    assert set(by_code["quantitySeat"]) == {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "effect",
        "valueType",
        "status",
        "minimum",
        "maximum",
    }
    for query in ("fields=bogus", "fields=allowedValues.x", "fields="):
        bad = env.call("GET", COLLECTION, query=query)
        assert bad[0] == 400, query
    assert env.vp.calls == []
    assert uuid.UUID(install_id)


def test_get_returns_modifier_projects_fields_and_404s(env: ModEnv) -> None:
    env.as_caller(PM)
    modifier_id = _seed_modifier(env.dsql, code="install", description="desc")
    result = env.call("GET", _item(modifier_id))
    assert result[0] == 200
    body = _body(result)
    assert body["id"] == modifier_id
    assert body["@type"] == "Modifier"
    assert body["href"] == f"{COLLECTION}/{modifier_id}"
    assert body["description"] == "desc"
    projected = env.call("GET", _item(modifier_id), query="fields=name")
    assert projected[0] == 200
    assert set(_body(projected)) == {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "effect",
        "valueType",
        "status",
        "allowedValues",
    }
    assert env.vp.calls == []
    unknown = env.call("GET", _item(str(uuid.uuid4())))
    assert unknown[0] == 404
    malformed = env.call("GET", _item("md-does-not-exist"))
    assert malformed[0] == 404
    assert "code" in _body(malformed) and "reason" in _body(malformed)


def test_get_retired_modifier_is_readable(env: ModEnv) -> None:
    env.as_caller(PM)
    modifier_id = _seed_modifier(env.dsql, status="retired")
    result = env.call("GET", _item(modifier_id))
    assert result[0] == 200
    assert _body(result)["status"] == "retired"


def test_list_and_get_work_for_any_authenticated_role(env: ModEnv) -> None:
    modifier_id = _seed_modifier(env.dsql)
    for caller in (PM, CATALOG_MANAGER, M2M):
        env.as_caller(caller)
        assert env.call("GET", COLLECTION)[0] == 200
        assert env.call("GET", _item(modifier_id))[0] == 200
    assert env.vp.calls == []


# ==========================================================================
# Structural retire-never-delete (T-3/V-2)
# ==========================================================================


def test_no_delete_route_delete_and_put_answer_404(env: ModEnv) -> None:
    env.as_caller(ADMIN)
    modifier_id = _seed_modifier(env.dsql)
    for method in ("DELETE", "PUT", "POST", "HEAD", "OPTIONS"):
        item_result = env.call(method, _item(modifier_id))
        assert item_result[0] == 404, method
    for method in ("DELETE", "PUT", "PATCH"):
        collection_result = env.call(method, COLLECTION)
        assert collection_result[0] == 404, method
    # The item handler itself answers any non-GET/PATCH method with TMF 404.
    direct = modifiers.item_handler(
        make_api_event(method="DELETE", path=_item(modifier_id)), None
    )
    assert direct["statusCode"] == 404
    assert len(env.dsql.modifiers) == 1
    assert env.dsql.modifiers[0]["id"] == modifier_id


def test_no_delete_statement_exists_in_the_module() -> None:
    source = Path(modifiers.__file__).resolve().read_text(encoding="utf-8").upper()
    assert "DELETE FROM" not in source
    assert "TRUNCATE" not in source
