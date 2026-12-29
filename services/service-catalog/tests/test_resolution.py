"""Archetype resolution query (task 5.6, Workflow C): ``GET /archetypeResolution``.

Driven through ``resolution.resolve_handler`` (the router route itself is
registered by task 5.7) over the in-memory MemStore — the repository and
registry work functions are patched as in the other handler tests — and a
scripted product-catalog port. No AWS.

Covers the verify clause of task 5.6: base and variant resolution, multi-pair
conditions requiring every pair, deterministic identical responses, no side
effects, 400 missing/empty version id, 404 malformed/unknown version, 409
unknown/retired archetype, 409 stale declaration naming modifier/value, the
defensive 409 on invalid pattern content, and 503 on peer failure.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import pytest
from conftest import BASE, Api
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import MemStore

from service_catalog import deps, resolution
from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)

AUTH = "Bearer SENTINEL-TOKEN-resolution-5c1e-do-not-leak"
CORR = "corr-res-1"
TRACE = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

BASE_PATTERN = "7f1c2d3e-0000-4000-8000-000000000001"
VARIANT_PATTERN = "7f1c2d3e-0000-4000-8000-000000000002"
MULTI_BASE_PATTERN = "7f1c2d3e-0000-4000-8000-000000000003"
MULTI_VARIANT_PATTERN = "7f1c2d3e-0000-4000-8000-000000000004"
INHERIT_PATTERN = "7f1c2d3e-0000-4000-8000-000000000005"
PSV = "6b1c2d3e-0000-4000-8000-000000000010"
PSV_OTHER = "6b1c2d3e-0000-4000-8000-000000000011"

ARCHETYPE_CODE = "managed-hardware-service"

BASE_STEPS: list[dict[str, Any]] = [
    {"id": "prepare", "name": "Prepare", "kind": "callSystem", "ponr": False},
    {
        "id": "service-activated",
        "name": "Service activated",
        "kind": "callSystem",
        "ponr": True,
    },
]
CONSTRUCTION_STEPS: list[dict[str, Any]] = [
    {"id": "prepare", "name": "Prepare", "kind": "callSystem", "ponr": False},
    {
        "id": "construction-complete",
        "name": "Construction complete",
        "kind": "callSystem",
        "ponr": True,
    },
]


class FakeCatalog:
    """Scripted product-catalog port (returns a view or raises a fault)."""

    def __init__(self) -> None:
        self.specs: dict[str, ProductSpecView] = {}
        self.fault: BaseException | None = None
        self.calls: list[tuple[str, str, str | None, str | None]] = []

    def put(self, spec: ProductSpecView) -> None:
        self.specs[spec.id] = spec

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        self.calls.append((spec_id, authorization, correlation_id, traceparent))
        if self.fault is not None:
            raise self.fault
        spec = self.specs.get(spec_id)
        if spec is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message=f"Product specification version {spec_id} not found",
            )
        return spec


class Harness:
    def __init__(self, api: Api, catalog: FakeCatalog) -> None:
        self.api = api
        self.store = api.store
        self.sink = api.sink
        self.catalog = catalog

    def call(
        self,
        *,
        version_id: str | None = None,
        query: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        if query is None:
            query = (
                f"productSpecificationVersionId={version_id}"
                if version_id is not None
                else ""
            )
        event_headers: dict[str, str] = {
            "Authorization": AUTH,
            "X-Correlation-Id": CORR,
            "traceparent": TRACE,
        }
        if headers is not None:
            event_headers.update(headers)
        event = make_api_event(
            method="GET",
            path=f"{BASE}/archetypeResolution",
            query_string=query,
            headers=event_headers,
        )
        result: dict[str, Any] = resolution.resolve_handler(event, None)
        raw_body = result.get("body")
        payload: Any = json.loads(raw_body) if raw_body else None
        raw_headers: dict[str, Any] = result.get("headers") or {}
        return (
            int(result["statusCode"]),
            payload,
            {str(k): str(v) for k, v in raw_headers.items()},
        )


# --------------------------------------------------------------------------
# Seeding helpers (MemStore row shapes)
# --------------------------------------------------------------------------


def seed_modifier(
    store: MemStore,
    code: str,
    *,
    value_type: str = "enumerated",
    allowed: list[str] | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
    status: str = "active",
) -> dict[str, Any]:
    modifier_id = str(uuid.uuid4())
    modifier: dict[str, Any] = store.insert_modifier(
        None,
        modifier_id=modifier_id,
        code=code,
        name=code,
        description=None,
        effect="effect",
        value_type=value_type,
        minimum=minimum,
        maximum=maximum,
        allowed_values=allowed if allowed is not None else [],
        created_by="sub-designer",
    )
    if status == "retired":
        store.retire_modifier(None, modifier_id)
    return modifier


def seed_archetype(
    store: MemStore,
    *,
    code: str = ARCHETYPE_CODE,
    name: str = "Managed Hardware + Service",
    pattern_id: str = BASE_PATTERN,
    ponr_milestone: str = "Service activated",
    applicable_modifiers: list[str] | None = None,
    variants: list[dict[str, Any]] | None = None,
    status: str = "active",
) -> dict[str, Any]:
    archetype_id = str(uuid.uuid4())
    archetype: dict[str, Any] = store.insert_archetype(
        None,
        archetype_id=archetype_id,
        code=code,
        name=name,
        description=None,
        pattern_id=pattern_id,
        ponr_milestone=ponr_milestone,
        applicable_modifiers=(
            applicable_modifiers
            if applicable_modifiers is not None
            else ["billingModel", "buildRequired", "quantitySeat"]
        ),
        created_by="sub-designer",
        variants=variants or [],
    )
    if status == "retired":
        store.retire_archetype(None, archetype_id)
    return archetype


def seed_pattern(
    store: MemStore,
    pattern_id: str,
    *,
    version: int = 1,
    steps: list[dict[str, Any]] | None = None,
    status: str = "published",
) -> None:
    step_list = steps if steps is not None else copy.deepcopy(BASE_STEPS)
    store.patterns[pattern_id] = {
        "id": pattern_id,
        "spec_id": str(uuid.uuid4()),
        "version_number": version,
        "name": None,
        "description": None,
        "lifecycle_status": status,
        "dsl_version": "1.0",
        "step_count": len(step_list),
        "content": {"steps": step_list},
        "content_sha256": "a" * 64,
        "row_version": 0,
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def archetype_by_code(store: MemStore, code: str) -> dict[str, Any]:
    return next(a for a in store.archetypes.values() if a["code"] == code)


def enumerated(code: str, value: str) -> ModifierDeclarationView:
    return ModifierDeclarationView(modifier=code, value=value)


def integer(code: str, minimum: int, maximum: int) -> ModifierDeclarationView:
    return ModifierDeclarationView(modifier=code, minimum=minimum, maximum=maximum)


def spec_view(
    *,
    archetype: str | None = ARCHETYPE_CODE,
    modifiers: tuple[ModifierDeclarationView, ...] = (),
    lifecycle_status: str = "active",
    spec_id: str = PSV,
) -> ProductSpecView:
    return ProductSpecView(
        id=spec_id,
        lifecycle_status=lifecycle_status,
        characteristics={},
        service_links=(),
        archetype=archetype,
        modifiers=modifiers,
    )


def standard_declaration(
    *,
    build_required: str = "no",
    delivery: str = "onNet",
    install: str = "self",
    quantity: tuple[int, int] = (1, 50),
) -> tuple[ModifierDeclarationView, ...]:
    return (
        enumerated("billingModel", "flatRecurring"),
        enumerated("buildRequired", build_required),
        enumerated("delivery", delivery),
        enumerated("install", install),
        integer("quantitySeat", quantity[0], quantity[1]),
    )


def _pattern_href(pattern_id: str) -> str:
    return f"{BASE}/fulfillmentPattern/{pattern_id}"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def h(api: Api) -> Harness:
    catalog = FakeCatalog()
    deps.set_catalog(catalog)
    return Harness(api, catalog)


@pytest.fixture
def world(h: Harness) -> Harness:
    store = h.store
    seed_pattern(store, BASE_PATTERN, version=2)
    seed_pattern(
        store, VARIANT_PATTERN, version=3, steps=copy.deepcopy(CONSTRUCTION_STEPS)
    )
    seed_modifier(store, "billingModel", allowed=["flatRecurring", "usage"])
    seed_modifier(store, "buildRequired", allowed=["yes", "no"])
    seed_modifier(store, "delivery", allowed=["onNet", "offNet"])
    seed_modifier(store, "install", allowed=["self", "pro"])
    seed_modifier(store, "quantitySeat", value_type="integer", minimum=1, maximum=10000)
    seed_archetype(
        store,
        applicable_modifiers=[
            "billingModel",
            "buildRequired",
            "delivery",
            "install",
            "quantitySeat",
        ],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            }
        ],
    )
    store.writes.clear()
    return h


# ==========================================================================
# Resolution results: base, variant, multi-pair, inherited override
# ==========================================================================


def test_service_catalog__archetype_resolution__valid_specification_resolves_base(
    world: Harness,
) -> None:
    arch = archetype_by_code(world.store, ARCHETYPE_CODE)
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 200
    assert body == {
        "productSpecificationVersionId": PSV,
        "archetype": {"id": arch["id"], "code": ARCHETYPE_CODE, "name": arch["name"]},
        "modifiers": [
            {"modifier": "billingModel", "value": "flatRecurring"},
            {"modifier": "buildRequired", "value": "no"},
            {"modifier": "delivery", "value": "onNet"},
            {"modifier": "install", "value": "self"},
            {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        ],
        "matchedVariant": None,
        "resolvedPattern": {
            "id": BASE_PATTERN,
            "href": _pattern_href(BASE_PATTERN),
            "version": 2,
            "lifecycleStatus": "published",
        },
        "ponrMilestone": {"name": "Service activated", "stepId": "service-activated"},
    }


def test_fulfillment_patterns__resolution_selects_variant__matching_variant_selected(
    world: Harness,
) -> None:
    arch = archetype_by_code(world.store, ARCHETYPE_CODE)
    world.catalog.put(spec_view(modifiers=standard_declaration(build_required="yes")))
    status, body, _ = world.call(version_id=PSV)
    assert status == 200
    assert body["archetype"]["id"] == arch["id"]
    assert body["matchedVariant"] == {
        "condition": [{"modifier": "buildRequired", "value": "yes"}],
        "pattern": {
            "id": VARIANT_PATTERN,
            "href": _pattern_href(VARIANT_PATTERN),
            "@type": "FulfillmentPatternRef",
        },
        "ponrMilestone": "Construction complete",
    }
    assert body["resolvedPattern"] == {
        "id": VARIANT_PATTERN,
        "href": _pattern_href(VARIANT_PATTERN),
        "version": 3,
        "lifecycleStatus": "published",
    }
    assert body["ponrMilestone"] == {
        "name": "Construction complete",
        "stepId": "construction-complete",
    }


def test_fulfillment_patterns__resolution_selects_variant__multi_pair_requires_every_pair(
    world: Harness,
) -> None:
    store = world.store
    seed_pattern(store, MULTI_BASE_PATTERN, version=1)
    seed_pattern(
        store,
        MULTI_VARIANT_PATTERN,
        version=2,
        steps=copy.deepcopy(CONSTRUCTION_STEPS),
    )
    seed_archetype(
        store,
        code="multi-pair-archetype",
        pattern_id=MULTI_BASE_PATTERN,
        ponr_milestone="Service activated",
        applicable_modifiers=["buildRequired", "delivery"],
        variants=[
            {
                "pattern_id": MULTI_VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [
                    {"modifier": "buildRequired", "value": "yes"},
                    {"modifier": "delivery", "value": "offNet"},
                ],
            }
        ],
    )
    store.writes.clear()
    world.catalog.put(
        spec_view(
            spec_id=PSV,
            archetype="multi-pair-archetype",
            modifiers=(
                enumerated("buildRequired", "yes"),
                enumerated("delivery", "offNet"),
            ),
        )
    )
    world.catalog.put(
        spec_view(
            spec_id=PSV_OTHER,
            archetype="multi-pair-archetype",
            modifiers=(
                enumerated("buildRequired", "yes"),
                enumerated("delivery", "onNet"),
            ),
        )
    )
    status_match, body_match, _ = world.call(version_id=PSV)
    status_base, body_base, _ = world.call(version_id=PSV_OTHER)
    assert status_match == 200 and body_match["matchedVariant"] is not None
    assert body_match["resolvedPattern"]["id"] == MULTI_VARIANT_PATTERN
    assert body_match["ponrMilestone"] == {
        "name": "Construction complete",
        "stepId": "construction-complete",
    }
    assert status_base == 200 and body_base["matchedVariant"] is None
    assert body_base["resolvedPattern"]["id"] == MULTI_BASE_PATTERN
    assert body_base["ponrMilestone"] == {
        "name": "Service activated",
        "stepId": "service-activated",
    }


def test_fulfillment_patterns__resolution_selects_variant__inherits_default_milestone(
    world: Harness,
) -> None:
    store = world.store
    seed_pattern(store, INHERIT_PATTERN, version=4, steps=copy.deepcopy(BASE_STEPS))
    seed_archetype(
        store,
        code="inherit-variant",
        pattern_id=BASE_PATTERN,
        ponr_milestone="Service activated",
        applicable_modifiers=["install"],
        variants=[
            {
                "pattern_id": INHERIT_PATTERN,
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    store.writes.clear()
    world.catalog.put(
        spec_view(
            archetype="inherit-variant",
            modifiers=(enumerated("install", "pro"),),
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 200
    assert body["matchedVariant"] == {
        "condition": [{"modifier": "install", "value": "pro"}],
        "pattern": {
            "id": INHERIT_PATTERN,
            "href": _pattern_href(INHERIT_PATTERN),
            "@type": "FulfillmentPatternRef",
        },
    }
    assert body["resolvedPattern"] == {
        "id": INHERIT_PATTERN,
        "href": _pattern_href(INHERIT_PATTERN),
        "version": 4,
        "lifecycleStatus": "published",
    }
    assert body["ponrMilestone"] == {
        "name": "Service activated",
        "stepId": "service-activated",
    }


# ==========================================================================
# Determinism, no cache, no side effects, token forwarding
# ==========================================================================


def test_fulfillment_patterns__resolution_is_deterministic__identical_responses(
    world: Harness,
) -> None:
    world.catalog.put(spec_view(modifiers=standard_declaration(build_required="yes")))
    first_status, first_body, _ = world.call(version_id=PSV)
    second_status, second_body, _ = world.call(version_id=PSV)
    assert first_status == second_status == 200
    assert first_body == second_body
    # single peer GET per call: no cache
    assert world.catalog.calls == [
        (PSV, AUTH, CORR, TRACE),
        (PSV, AUTH, CORR, TRACE),
    ]
    assert world.store.writes == []


def test_fulfillment_patterns__resolution_has_no_side_effects(world: Harness) -> None:
    before = copy.deepcopy(
        (
            world.store.archetypes,
            world.store.modifiers,
            world.store.patterns,
            world.store.registry_guard,
            world.store.writes,
            world.sink.events,
        )
    )
    world.catalog.put(spec_view(modifiers=standard_declaration(build_required="yes")))
    status, body, _ = world.call(version_id=PSV)
    assert status == 200 and body["matchedVariant"] is not None
    after = (
        world.store.archetypes,
        world.store.modifiers,
        world.store.patterns,
        world.store.registry_guard,
        world.store.writes,
        world.sink.events,
    )
    assert after == before
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__forwards_token_and_correlation(
    world: Harness,
) -> None:
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, headers = world.call(version_id=PSV)
    assert status == 200
    assert world.catalog.calls == [(PSV, AUTH, CORR, TRACE)]
    assert headers["x-correlation-id"] == CORR
    assert AUTH not in json.dumps(body)


# ==========================================================================
# 400 — missing or empty version id (before any peer call)
# ==========================================================================


@pytest.mark.parametrize(
    ("query", "fragment"),
    [
        ("", "productSpecificationVersionId"),
        ("productSpecificationVersionId=", "productSpecificationVersionId"),
        ("other=1", "productSpecificationVersionId"),
    ],
)
def test_service_catalog__archetype_resolution__missing_or_empty_version_id_is_400(
    h: Harness, query: str, fragment: str
) -> None:
    status, body, _ = h.call(query=query)
    assert status == 400 and body["reason"] == "InvalidInput"
    assert fragment in body["message"]
    assert h.catalog.calls == []


# ==========================================================================
# 404 — malformed version id (no peer call) and unknown version (peer 404)
# ==========================================================================


@pytest.mark.parametrize(
    "bad",
    [
        "ps-does-not-exist",
        "not-a-uuid",
        "..",
        "a/b",
        "6b1c2d3e-0000-4000-8000-00000000001",
    ],
)
def test_service_catalog__archetype_resolution__malformed_version_id_is_404(
    h: Harness, bad: str
) -> None:
    status, body, _ = h.call(version_id=bad)
    assert status == 404 and body["code"] == "404" and body["reason"] == "NotFound"
    assert bad in body["message"]
    assert h.catalog.calls == []


def test_service_catalog__archetype_resolution__unknown_version_id_is_404(
    h: Harness,
) -> None:
    status, body, _ = h.call(version_id=PSV)
    assert status == 404 and body["reason"] == "NotFound"
    assert PSV in body["message"]
    assert h.catalog.calls == [(PSV, AUTH, CORR, TRACE)]
    assert h.sink.events == []


# ==========================================================================
# 409 — unknown/retired archetype and stale declarations
# ==========================================================================


def test_service_catalog__archetype_resolution__unknown_archetype_is_stale(
    world: Harness,
) -> None:
    world.catalog.put(
        spec_view(
            archetype="unknown-archetype",
            modifiers=(enumerated("install", "self"),),
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "unknown-archetype" in body["message"]
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__legacy_spec_without_archetype_is_stale(
    world: Harness,
) -> None:
    world.catalog.put(spec_view(archetype=None, modifiers=()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "archetype" in body["message"]
    assert world.store.writes == []


def test_service_catalog__archetype_resolution__retired_archetype_is_conflict(
    world: Harness,
) -> None:
    arch = archetype_by_code(world.store, ARCHETYPE_CODE)
    world.store.retire_archetype(None, arch["id"])
    world.store.writes.clear()
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert ARCHETYPE_CODE in body["message"] and "retired" in body["message"]
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__stale_non_applicable_modifier(
    world: Harness,
) -> None:
    store = world.store
    seed_archetype(
        store, code="install-only", applicable_modifiers=["install"], variants=[]
    )
    store.writes.clear()
    world.catalog.put(
        spec_view(
            archetype="install-only",
            modifiers=(
                enumerated("install", "self"),
                enumerated("billingModel", "flatRecurring"),
            ),
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "billingModel" in body["message"]
    assert store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__stale_disallowed_value_names_modifier_and_value(
    world: Harness,
) -> None:
    world.catalog.put(spec_view(modifiers=standard_declaration(install="takeover")))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "install" in body["message"] and "takeover" in body["message"]
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__stale_missing_required_modifier(
    world: Harness,
) -> None:
    world.catalog.put(
        spec_view(
            modifiers=(
                enumerated("billingModel", "flatRecurring"),
                enumerated("buildRequired", "no"),
                enumerated("install", "self"),
                integer("quantitySeat", 1, 50),
            )
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "delivery" in body["message"]
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__stale_retired_modifier(
    world: Harness,
) -> None:
    store = world.store
    delivery = next(m for m in store.modifiers.values() if m["code"] == "delivery")
    store.retire_modifier(None, delivery["id"])
    store.writes.clear()
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StaleDeclaration"
    assert "delivery" in body["message"] and "retired" in body["message"]
    assert store.writes == [] and world.sink.events == []


# ==========================================================================
# Defensive 409 on invalid pattern content / milestone invariant
# ==========================================================================


@pytest.mark.parametrize(
    ("steps", "fragments"),
    [
        (
            [{"id": "prepare", "name": "Prepare", "ponr": False}],
            (BASE_PATTERN, "PONR"),
        ),
        (
            [
                {"id": "prepare", "name": "Prepare", "ponr": False},
                {"id": "first", "name": "First", "ponr": True},
                {"id": "second", "name": "Second", "ponr": True},
            ],
            (BASE_PATTERN, "'first'", "'second'"),
        ),
        (
            [
                {"id": "prepare", "name": "Prepare", "ponr": False},
                {"id": "service-activated", "name": "  ", "ponr": True},
            ],
            (BASE_PATTERN, "'service-activated'", "no name"),
        ),
        (
            [
                {"id": "prepare", "name": "Prepare", "ponr": False},
                {"name": "Service activated", "ponr": True},
            ],
            (BASE_PATTERN, "no id"),
        ),
    ],
)
def test_service_catalog__archetype_resolution__defensive_conflict_on_invalid_pattern(
    world: Harness,
    steps: list[dict[str, Any]],
    fragments: tuple[str, ...],
) -> None:
    world.store.patterns[BASE_PATTERN]["content"] = {"steps": copy.deepcopy(steps)}
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    for fragment in fragments:
        assert fragment in body["message"]
    assert world.store.writes == [] and world.sink.events == []


def test_service_catalog__archetype_resolution__defensive_conflict_on_malformed_steps(
    world: Harness,
) -> None:
    world.store.patterns[BASE_PATTERN]["content"] = {"steps": "not-a-list"}
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert BASE_PATTERN in body["message"]
    assert world.store.writes == []


def test_service_catalog__archetype_resolution__defensive_conflict_on_missing_pattern(
    world: Harness,
) -> None:
    del world.store.patterns[BASE_PATTERN]
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert BASE_PATTERN in body["message"]
    assert world.store.writes == []


def test_service_catalog__archetype_resolution__defensive_conflict_on_unpublished_pattern(
    world: Harness,
) -> None:
    world.store.patterns[BASE_PATTERN]["lifecycle_status"] = "draft"
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert BASE_PATTERN in body["message"] and "draft" in body["message"]
    assert world.store.writes == []


def test_service_catalog__archetype_resolution__defensive_milestone_mismatch_base(
    world: Harness,
) -> None:
    seed_archetype(
        world.store,
        code="milestone-mismatch",
        pattern_id=BASE_PATTERN,
        ponr_milestone="Install scheduled",
        applicable_modifiers=["install"],
        variants=[],
    )
    world.store.writes.clear()
    world.catalog.put(
        spec_view(
            archetype="milestone-mismatch",
            modifiers=(enumerated("install", "self"),),
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert "Install scheduled" in body["message"]
    assert BASE_PATTERN in body["message"] and "Service activated" in body["message"]
    assert world.store.writes == []


def test_service_catalog__archetype_resolution__defensive_milestone_mismatch_variant(
    world: Harness,
) -> None:
    seed_archetype(
        world.store,
        code="override-mismatch",
        pattern_id=BASE_PATTERN,
        ponr_milestone="Service activated",
        applicable_modifiers=["buildRequired"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Wrong milestone",
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            }
        ],
    )
    world.store.writes.clear()
    world.catalog.put(
        spec_view(
            archetype="override-mismatch",
            modifiers=(enumerated("buildRequired", "yes"),),
        )
    )
    status, body, _ = world.call(version_id=PSV)
    assert status == 409 and body["reason"] == "StateConflict"
    assert "Wrong milestone" in body["message"]
    assert (
        VARIANT_PATTERN in body["message"]
        and "Construction complete" in body["message"]
    )
    assert world.store.writes == []


# ==========================================================================
# 503 — fail closed when product-catalog is unavailable
# ==========================================================================


@pytest.mark.parametrize(
    "fault",
    [
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (upstream status 5xx)",
        ),
        TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message="peer said forbidden",
        ),
        TimeoutError("timed out"),
        RuntimeError("boom"),
    ],
)
def test_service_catalog__archetype_resolution__peer_failure_is_503(
    world: Harness, fault: BaseException
) -> None:
    world.catalog.put(spec_view(modifiers=standard_declaration()))
    world.catalog.fault = fault
    status, body, _ = world.call(version_id=PSV)
    assert status == 503 and body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in body["message"]
    assert "boom" not in body["message"] and "timed out" not in body["message"]
    assert world.store.writes == [] and world.sink.events == []


# ==========================================================================
# Authentication required (no Cedar call on reads)
# ==========================================================================


def test_service_catalog__archetype_resolution__unauthenticated_request_is_401() -> (
    None
):
    event = make_api_event(
        method="GET",
        path=f"{BASE}/archetypeResolution",
        query_string=f"productSpecificationVersionId={PSV}",
    )
    result: dict[str, Any] = resolution.resolve_handler(event, None)
    body: Any = json.loads(result["body"])
    assert int(result["statusCode"]) == 401
    assert body["code"] == "401" and body["reason"] == "MissingToken"
