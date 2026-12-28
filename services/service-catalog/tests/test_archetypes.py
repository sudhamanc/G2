"""Unit tests for the service-catalog ``/archetype`` handlers (task 5.4).

Workflows A and B (archetype side): list, create, get and merge-patch with
retirement, driven through the real ``tmf_handler`` stack (authn, idempotency,
correlation, error mapping) over the in-memory ``sc_fakedb.FakeDSQL`` engine,
a fake policy client, a fake product-catalog peer and a fake hub publisher — no
AWS. Covers the closed payloads, rules 4a-4g validation, Cedar fail-closed
gating, duplicate/reactivation/guard conflicts, fail-closed peer reads,
one-event-per-create/retirement outbox semantics, audit with prior/new values,
idempotent replay and a failed command not consuming its key, paging/filter/
``fields=`` validation and the OCC retry / exhaustion behaviour.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self

import pytest
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from sc_fakedb import FakeDSQL, FakeDSQLProvider
from service_catalog_principals import PM, SERVICE_DESIGNER

from service_catalog import archetypes, deps
from service_catalog import registry_repository as reg
from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)

BASE = "/tmf-api/serviceCatalogManagement/v5"
COLLECTION = f"{BASE}/archetype"

# -- deterministic fixtures -------------------------------------------------

P_MAIN = "33333333-3333-3333-3333-333333333333"  # published, PONR "Delivery confirmed"
P_VARIANT = "44444444-4444-4444-4444-444444444444"  # PONR "Construction complete"
P_SERVICE = "55555555-5555-5555-5555-555555555555"  # PONR "Service activated"
P_HANDOFF = "66666666-6666-6666-6666-666666666666"  # PONR "Handoff complete"
P_BUILD = "77777777-7777-7777-7777-777777777777"  # PONR "Build approved"
P_DRAFT = "88888888-8888-8888-8888-888888888888"  # draft
P_TEST = "99999999-9999-9999-9999-999999999999"  # test
P_RETIRED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"  # retired
P_NO_PONR = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"  # no PONR-flagged step
P_TWO_PONR = "cccccccc-cccc-cccc-cccc-cccccccccccc"  # two PONR-flagged steps
P_UNNAMED = "dddddddd-dddd-dddd-dddd-dddddddddddd"  # single unnamed PONR step
UNKNOWN_PATTERN = "ffffffff-ffff-ffff-ffff-ffffffffffff"
UNKNOWN_UUID = "00000000-0000-4000-8000-000000000999"
SPEC_ID = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
SENTINEL_TOKEN = "Bearer caller-token-123"
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def _step(
    step_id: str, *, name: str | None = None, ponr: bool = False
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": step_id, "kind": "callSystem", "ponr": ponr}
    if name is not None:
        out["name"] = name
    return out


def _pattern_row(
    pattern_id: str, *, status: str = "published", steps: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "id": pattern_id,
        "spec_id": SPEC_ID,
        "version_number": 1,
        "name": None,
        "description": None,
        "lifecycle_status": status,
        "dsl_version": "1.0",
        "step_count": len(steps),
        "content": {"dslVersion": "1.0", "steps": steps},
        "content_sha256": "a" * 64,
        "row_version": 0,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
    }


class FakeVP:
    """Scripted Verified Permissions client; records every decision call."""

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class FakePublisher:
    """Collects published envelopes; optionally raises on publish."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class FakeCatalog:
    """Fake product-catalog peer for the active-specification guard read."""

    def __init__(
        self,
        views: Sequence[ProductSpecView] = (),
        raises: Exception | None = None,
    ) -> None:
        self.views = tuple(views)
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        raise AssertionError("archetype handlers only use the collection read")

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
        if self.raises is not None:
            raise self.raises
        return self.views


class Env:
    """The handler stack over FakeDSQL + fake policy + fake peer + publisher."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dsql: FakeDSQL,
        vp: FakeVP,
        publisher: FakePublisher,
        catalog: FakeCatalog,
    ) -> None:
        self.monkeypatch = monkeypatch
        self.dsql = dsql
        self.vp = vp
        self.publisher = publisher
        self.catalog = catalog
        self.caller: Caller = SERVICE_DESIGNER
        self.modifier_ids: dict[str, str] = {}
        self._seed_patterns()
        self._seed_modifiers()
        monkeypatch.setattr("galaxy_common.handler.authenticate", self._authenticate)
        deps.set_provider(FakeDSQLProvider(dsql))
        deps.set_vp_client(vp)
        deps.set_publisher(publisher)
        deps.set_catalog(catalog)
        self.dsql.executed.clear()

    # -- setup --------------------------------------------------------------
    def _authenticate(self, event: Any, config: Any) -> Caller:
        auth_module._current_caller.set(self.caller)
        return self.caller

    def _seed_patterns(self) -> None:
        rows = [
            _pattern_row(
                P_MAIN,
                steps=[
                    _step("design"),
                    _step("delivery", name="Delivery confirmed", ponr=True),
                ],
            ),
            _pattern_row(
                P_VARIANT,
                steps=[
                    _step("prepare"),
                    _step("construct", name="Construction complete", ponr=True),
                ],
            ),
            _pattern_row(
                P_SERVICE,
                steps=[_step("activate", name="Service activated", ponr=True)],
            ),
            _pattern_row(
                P_HANDOFF, steps=[_step("handoff", name="Handoff complete", ponr=True)]
            ),
            _pattern_row(
                P_BUILD, steps=[_step("approve", name="Build approved", ponr=True)]
            ),
            _pattern_row(
                P_DRAFT,
                status="draft",
                steps=[_step("activate", name="Service activated", ponr=True)],
            ),
            _pattern_row(
                P_TEST,
                status="test",
                steps=[_step("activate", name="Service activated", ponr=True)],
            ),
            _pattern_row(
                P_RETIRED,
                status="retired",
                steps=[_step("activate", name="Service activated", ponr=True)],
            ),
            _pattern_row(P_NO_PONR, steps=[_step("a"), _step("b")]),
            _pattern_row(
                P_TWO_PONR,
                steps=[
                    _step("a", name="One", ponr=True),
                    _step("b", name="Two", ponr=True),
                ],
            ),
            _pattern_row(P_UNNAMED, steps=[_step("a", ponr=True)]),
        ]
        self.dsql.seed("service_catalog_pattern", rows)

    def _seed_modifier(
        self,
        code: str,
        *,
        value_type: str = "enumerated",
        allowed_values: Sequence[str] = (),
        minimum: int | None = None,
        maximum: int | None = None,
        status: str = "active",
    ) -> str:
        modifier_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"modifier.{code}"))
        reg.insert_modifier(
            self.dsql,
            modifier_id=modifier_id,
            code=code,
            name=code,
            description=None,
            effect=f"Effect of {code}",
            value_type=value_type,
            minimum=minimum,
            maximum=maximum,
            allowed_values=list(allowed_values),
            created_by="seed",
        )
        if status == "retired":
            reg.retire_modifier(self.dsql, modifier_id)
        self.modifier_ids[code] = modifier_id
        return modifier_id

    def _seed_modifiers(self) -> None:
        self._seed_modifier(
            "install", allowed_values=["self", "pro", "takeover", "none"]
        )
        self._seed_modifier(
            "billingModel",
            allowed_values=[
                "flatRecurring",
                "tiered",
                "perSeat",
                "usage",
                "oneTime",
                "milestone",
            ],
        )
        self._seed_modifier("buildRequired", allowed_values=["yes", "no"])
        self._seed_modifier(
            "delivery", allowed_values=["onNet", "offNet", "partner", "external"]
        )
        self._seed_modifier("highAvailability", allowed_values=["yes", "no"])
        self._seed_modifier("siteBound", allowed_values=["yes", "no"])
        self._seed_modifier(
            "quantitySeat", value_type="integer", minimum=1, maximum=10000
        )
        self._seed_modifier(
            "surgeProtection", allowed_values=["basic"], status="retired"
        )

    def use_dsql(self, dsql: FakeDSQL) -> None:
        self.dsql = dsql
        deps.set_provider(FakeDSQLProvider(dsql))

    def seed_archetype(
        self,
        *,
        code: str,
        pattern_id: str = P_MAIN,
        ponr_milestone: str = "Delivery confirmed",
        applicable_modifiers: Sequence[str] = ("billingModel",),
        variants: Sequence[dict[str, Any]] = (),
        status: str = "active",
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        archetype_id = str(uuid.uuid4())
        reg.insert_archetype(
            self.dsql,
            archetype_id=archetype_id,
            code=code,
            name=name or code,
            description=description,
            pattern_id=pattern_id,
            ponr_milestone=ponr_milestone,
            applicable_modifiers=list(applicable_modifiers),
            created_by="seed",
            variants=list(variants),
        )
        if status == "retired":
            reg.retire_archetype(self.dsql, archetype_id)
        loaded = reg.load_archetype(self.dsql, archetype_id)
        assert loaded is not None
        return loaded

    # -- calls ----------------------------------------------------------------
    @staticmethod
    def _handler_for(method: str, path: str) -> Any:
        segments = [s for s in path.split("/") if s]
        index = segments.index("archetype")
        if index + 1 == len(segments):
            if method == "GET":
                return archetypes.list_handler
            return archetypes.create_handler
        return archetypes.item_handler

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        full_path = path if path.startswith("/") else f"{BASE}/{path}"
        event = make_api_event(
            method=method,
            path=full_path,
            headers=headers,
            body=body,
            query_string=query,
        )
        result = self._handler_for(method, full_path)(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return int(result["statusCode"]), payload, dict(result["headers"])

    def list(self, query: str = "") -> tuple[int, Any, dict[str, str]]:
        return self.call("GET", "archetype", query=query)

    def get(
        self, archetype_id: str, query: str = ""
    ) -> tuple[int, Any, dict[str, str]]:
        return self.call("GET", f"archetype/{archetype_id}", query=query)

    def post(
        self,
        body: Any,
        *,
        key: str | None = "key-1",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        merged = dict(headers or {})
        if key is not None:
            merged["Idempotency-Key"] = key
        return self.call("POST", "archetype", body=body, headers=merged)

    def patch(
        self,
        archetype_id: str,
        body: Any,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        return self.call(
            "PATCH",
            f"archetype/{archetype_id}",
            body=body,
            query=query,
            headers=headers,
        )

    # -- inspection ------------------------------------------------------------
    def audit_records(self) -> list[dict[str, Any]]:
        return list(self.dsql.tables.get("service_catalog_audit_record", []))

    def outbox_rows(self) -> list[dict[str, Any]]:
        return list(self.dsql.tables.get("service_catalog_outbox", []))

    def archetype_rows(self) -> list[dict[str, Any]]:
        return list(self.dsql.tables.get("service_catalog_archetype", []))

    def snapshot(self) -> Any:
        keys = (
            "service_catalog_archetype",
            "service_catalog_archetype_variant",
            "service_catalog_modifier",
            "service_catalog_audit_record",
            "service_catalog_outbox",
            "service_catalog_registry_guard",
        )
        return copy.deepcopy({key: self.dsql.tables.get(key, []) for key in keys})

    def assert_unchanged(self, before: Any, published_before: int = 0) -> None:
        assert self.snapshot() == before, "a rejection must store nothing"
        assert len(self.publisher.published) == published_before


class OccConflict(Exception):
    """A DSQL serialization conflict (SQLSTATE 40001) for retry tests."""

    sqlstate = "40001"


class _RetryOnceDSQL(FakeDSQL):
    """Raises one serialization conflict on the guard upsert; a race winner
    commits and becomes visible to the retried attempt."""

    def __init__(self, winner_row: dict[str, Any]) -> None:
        super().__init__()
        self.winner_row = winner_row
        self.conflicts = 0

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
        if (
            self.conflicts == 0
            and "service_catalog_registry_guard" in sql
            and "ON CONFLICT" in sql.upper()
        ):
            self.conflicts += 1
            raise OccConflict()
        return super().execute(sql, params)

    def transaction(self) -> Any:
        return _RetryOnceTxn(self)


class _RetryOnceTxn:
    def __init__(self, conn: _RetryOnceDSQL) -> None:
        self._conn = conn
        self._inner: Any = None

    def __enter__(self) -> Self:
        if self._conn.conflicts == 1:
            self._conn.tables.setdefault("service_catalog_archetype", []).append(
                dict(self._conn.winner_row)
            )
        self._inner = FakeDSQL.transaction(self._conn)
        self._inner.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        return bool(self._inner.__exit__(exc_type, exc, tb))


class _AlwaysConflictDSQL(FakeDSQL):
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
        if "service_catalog_registry_guard" in sql and "ON CONFLICT" in sql.upper():
            raise OccConflict()
        return super().execute(sql, params)


def _archetype_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "pattern": {"id": P_MAIN},
        "ponrMilestone": "Delivery confirmed",
        "applicableModifiers": ["billingModel"],
    }
    body.update(overrides)
    return body


def _variant_body(
    *,
    pattern_id: str = P_VARIANT,
    condition: list[dict[str, Any]] | None = None,
    ponr_milestone: str | None = "Construction complete",
) -> dict[str, Any]:
    variant: dict[str, Any] = {
        "condition": (
            condition
            if condition is not None
            else [{"modifier": "buildRequired", "value": "yes"}]
        ),
        "pattern": {"id": pattern_id},
    }
    if ponr_milestone is not None:
        variant["ponrMilestone"] = ponr_milestone
    return variant


def _enumerated_spec(
    spec_id: str, archetype_code: str, **modifiers: str
) -> ProductSpecView:
    return ProductSpecView(
        id=spec_id,
        lifecycle_status="active",
        archetype=archetype_code,
        modifiers=tuple(
            ModifierDeclarationView(modifier=code, value=value)
            for code, value in sorted(modifiers.items())
        ),
    )


def _assert_rejected(
    env: Env,
    before: Any,
    published_before: int,
    response: tuple[int, Any, dict[str, str]],
    status: int,
    *,
    reason: str | None = None,
    needles: Sequence[str] = (),
) -> dict[str, Any]:
    code, body, _ = response
    assert code == status, body
    assert body["code"] == str(status)
    assert body["reason"], body
    if reason is not None:
        assert body["reason"] == reason, body
    message = body.get("message") or ""
    for needle in needles:
        assert needle in message, (needle, message)
    env.assert_unchanged(before, published_before)
    return body


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, moto_table: Any) -> Iterator[Env]:
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")
    dsql = FakeDSQL()
    vp = FakeVP()
    publisher = FakePublisher()
    catalog = FakeCatalog()
    yield Env(monkeypatch, dsql, vp, publisher, catalog)


# ==========================================================================
# Authentication and authorization (401 / 403 / 503)
# ==========================================================================


def test_service_catalog__auth__create_without_token_is_401() -> None:
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=_archetype_body(),
    )
    result = archetypes.create_handler(event, None)
    body = json.loads(result["body"])
    assert result["statusCode"] == 401
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"


def test_service_catalog__auth__list_and_item_without_token_are_401() -> None:
    list_result = archetypes.list_handler(
        make_api_event(method="GET", path=COLLECTION), None
    )
    assert list_result["statusCode"] == 401
    body = json.loads(list_result["body"])
    assert body["code"] == "401" and body["reason"]

    item_result = archetypes.item_handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{UNKNOWN_UUID}"), None
    )
    assert item_result["statusCode"] == 401


def test_service_catalog__authz__create_denied_is_403_before_any_work(env: Env) -> None:
    env.vp.decision = "EXPLICIT_DENY"
    before = env.snapshot()
    # An invalid body is still 403: Cedar runs before parse/validation.
    status, body, _ = env.post({"name": "no code"})
    assert status == 403
    assert body["reason"] == "Forbidden"
    env.assert_unchanged(before)
    assert env.vp.calls, "the Cedar decision must run"
    assert env.vp.calls[0]["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "manageArchetypeRegistry",
    }
    assert env.vp.calls[0]["resource"]["entityType"] == "ArchetypeRegistryResource"
    assert env.vp.calls[0]["principal"]["entityId"] == SERVICE_DESIGNER.subject
    assert env.catalog.calls == []


def test_service_catalog__authz__patch_denied_is_403_and_unchanged(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    env.vp.decision = "IMPLICIT_DENY"
    before = env.snapshot()
    status, body, _ = env.patch(existing["id"], {"description": "changed"})
    assert status == 403
    assert body["reason"] == "Forbidden"
    env.assert_unchanged(before)
    assert env.catalog.calls == []
    assert (
        env.vp.calls
        and env.vp.calls[0]["action"]["actionId"] == "manageArchetypeRegistry"
    )


def test_service_catalog__authz__vp_failure_is_503_policy_service_unavailable(
    env: Env,
) -> None:
    env.vp.raises = RuntimeError("policy service down")
    before = env.snapshot()
    status, body, _ = env.post(_archetype_body())
    assert status == 503
    assert body["reason"] == "PolicyServiceUnavailable"
    env.assert_unchanged(before)


def test_service_catalog__auth__reads_are_authentication_only(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    env.caller = PM
    status, listing, _ = env.list()
    assert status == 200
    assert [item["code"] for item in listing] == ["ship-and-bill"]
    status, item, _ = env.get(existing["id"])
    assert status == 200
    assert item["code"] == "ship-and-bill"
    assert env.vp.calls == [], "registry reads must make no Cedar call"


# ==========================================================================
# List and get handlers (auth-only reads, filters, paging, fields)
# ==========================================================================


def test_service_catalog__list__returns_all_including_retired_with_counts(
    env: Env,
) -> None:
    env.seed_archetype(code="a-one", description="first")
    env.seed_archetype(code="b-two", description="second")
    env.seed_archetype(code="c-retired", status="retired")
    status, body, headers = env.list()
    assert status == 200
    assert len(body) == 3
    assert {item["code"] for item in body} == {"a-one", "b-two", "c-retired"}
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "3"
    for item in body:
        assert item["@type"] == "Archetype"
        assert item["href"] == f"{COLLECTION}/{item['id']}"
        assert item["pattern"]["@type"] == "FulfillmentPatternRef"
        assert item["pattern"]["href"] == f"{BASE}/fulfillmentPattern/{P_MAIN}"


def test_service_catalog__list__filters_by_status_and_code_and_pages(env: Env) -> None:
    env.seed_archetype(code="a-one")
    env.seed_archetype(code="b-two")
    env.seed_archetype(code="c-retired", status="retired")

    status, body, headers = env.list("status=retired&offset=0&limit=2")
    assert status == 200
    assert [item["code"] for item in body] == ["c-retired"]
    assert all(item["status"] == "retired" for item in body)
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"

    status, body, headers = env.list("status=active&offset=1&limit=1")
    assert status == 200
    assert len(body) == 1
    assert body[0]["status"] == "active"
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "1"

    status, body, headers = env.list("code=b-two")
    assert status == 200
    assert [item["code"] for item in body] == ["b-two"]
    assert headers["x-total-count"] == "1"

    status, body, headers = env.list("status=active&code=b-two")
    assert status == 200
    assert [item["code"] for item in body] == ["b-two"]
    assert headers["x-total-count"] == "1"


def test_service_catalog__list__fields_projection_keeps_identity_and_required(
    env: Env,
) -> None:
    env.seed_archetype(code="a-one", description="first")
    status, body, _ = env.list("fields=code")
    assert status == 200
    item = body[0]
    for required in (
        "id",
        "href",
        "@type",
        "code",
        "name",
        "status",
        "pattern",
        "ponrMilestone",
        "applicableModifiers",
    ):
        assert required in item
        assert required not in (
            "description",
            "createdAt",
            "updatedAt",
            "patternVariants",
        )
    assert "description" not in item
    assert "createdAt" not in item
    assert "updatedAt" not in item

    status, body, _ = env.list("fields=description")
    assert status == 200
    assert body[0]["description"] == "first"
    assert "updatedAt" not in body[0]


@pytest.mark.parametrize(
    ("query", "needle"),
    [
        ("status=bogus", "status"),
        ("status=", "status"),
        ("offset=abc", "offset"),
        ("offset=-1", "offset"),
        ("limit=0", "limit"),
        ("limit=1001", "limit"),
        ("limit=abc", "limit"),
        ("fields=bogus", "bogus"),
        ("fields=patternVariants.condition", "patternVariants.condition"),
        ("fields=", "fields"),
        ("code=", "code"),
        ("code=" + "a" * 65, "code"),
    ],
)
def test_service_catalog__list__invalid_filters_paging_and_fields_are_400(
    env: Env, query: str, needle: str
) -> None:
    status, body, _ = env.list(query)
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert needle in (body.get("message") or "")


def test_service_catalog__list__empty_collection_returns_zero_counts(env: Env) -> None:
    status, body, headers = env.list()
    assert status == 200
    assert body == []
    assert headers["x-total-count"] == "0"
    assert headers["x-result-count"] == "0"


def test_service_catalog__get__unknown_and_malformed_ids_are_404(env: Env) -> None:
    for value in ("ar-does-not-exist", UNKNOWN_UUID):
        status, body, headers = env.get(value)
        assert status == 404
        assert body["code"] == "404"
        assert body["reason"] == "NotFound"
        assert headers["x-correlation-id"]


def test_service_catalog__get__returns_definition_with_fields_projection(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="ship-and-bill",
        name="Ship & Bill",
        description="Hardware-only sale",
        applicable_modifiers=["billingModel", "install"],
        variants=[
            {
                "pattern_id": P_VARIANT,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    status, body, _ = env.get(existing["id"])
    assert status == 200
    assert body["id"] == existing["id"]
    assert body["@type"] == "Archetype"
    assert body["href"] == f"{COLLECTION}/{existing['id']}"
    assert body["code"] == "ship-and-bill"
    assert body["status"] == "active"
    assert body["pattern"] == {
        "id": P_MAIN,
        "href": f"{BASE}/fulfillmentPattern/{P_MAIN}",
        "@type": "FulfillmentPatternRef",
    }
    assert body["ponrMilestone"] == "Delivery confirmed"
    assert body["applicableModifiers"] == ["billingModel", "install"]
    assert body["patternVariants"][0]["condition"] == [
        {"modifier": "install", "value": "pro"}
    ]
    assert body["patternVariants"][0]["ponrMilestone"] == "Construction complete"

    status, projected, _ = env.get(existing["id"], query="fields=description")
    assert status == 200
    assert projected["description"] == "Hardware-only sale"
    assert "updatedAt" not in projected
    assert "patternVariants" not in projected
    for required in (
        "code",
        "name",
        "status",
        "pattern",
        "ponrMilestone",
        "applicableModifiers",
    ):
        assert required in projected


def test_service_catalog__get__retired_definition_remains_readable(env: Env) -> None:
    existing = env.seed_archetype(code="legacy-dial-up", status="retired")
    status, body, _ = env.get(existing["id"])
    assert status == 200
    assert body["status"] == "retired"


# ==========================================================================
# Create — success, audit, event, idempotency
# ==========================================================================


def test_service_catalog__create__creates_active_archetype_with_location_audit_and_event(
    env: Env,
) -> None:
    status, body, headers = env.post(
        _archetype_body(),
        key="key-1",
        headers={"X-Correlation-Id": "corr-create"},
    )
    assert status == 201
    assert body["id"]
    assert body["@type"] == "Archetype"
    assert body["href"] == f"{COLLECTION}/{body['id']}"
    assert headers["location"] == body["href"]
    assert body["code"] == "ship-and-bill"
    assert body["name"] == "Ship & Bill"
    assert body["status"] == "active"
    assert body["pattern"]["id"] == P_MAIN
    assert body["ponrMilestone"] == "Delivery confirmed"
    assert body["applicableModifiers"] == ["billingModel"]
    assert "patternVariants" not in body
    assert body["createdAt"] and body["updatedAt"]

    # Exactly one audit row, created, environment dev, actor = caller sub.
    audits = env.audit_records()
    assert len(audits) == 1
    record = audits[0]
    assert record["entity_type"] == "archetype"
    assert record["entity_id"] == body["id"]
    assert record["action"] == "created"
    assert record["environment"] == "dev"
    assert record["actor_id"] == SERVICE_DESIGNER.subject
    assert record["correlation_id"] == "corr-create"
    assert record["new_values"]["code"] == "ship-and-bill"

    # Exactly one outbox row + one published envelope, contract shape.
    rows = env.outbox_rows()
    assert len(rows) == 1
    assert rows[0]["event_type"] == "ArchetypeStateChangeEvent"
    assert rows[0]["aggregate_id"] == body["id"]
    envelope = env.publisher.published[0]
    assert len(env.publisher.published) == 1
    assert envelope["id"] == rows[0]["id"]
    assert envelope["type"] == "galaxy.service-catalog.ArchetypeStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["subject"] == body["id"]
    assert envelope["correlationid"] == "corr-create"
    assert "orderid" not in envelope
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["event"]["archetype"] == {
        "id": body["id"],
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "status": "active",
    }
    # The created definition is immediately readable.
    status, read, _ = env.get(body["id"])
    assert status == 200 and read == body


def test_service_catalog__create__stores_variant_positions_and_milestone_override(
    env: Env,
) -> None:
    body = _archetype_body(
        code="managed-hardware-service",
        name="Managed Hardware + Service",
        applicableModifiers=["billingModel", "buildRequired"],
        patternVariants=[_variant_body()],
    )
    status, created, _ = env.post(body)
    assert status == 201
    assert created["patternVariants"] == [
        {
            "condition": [{"modifier": "buildRequired", "value": "yes"}],
            "pattern": {
                "id": P_VARIANT,
                "href": f"{BASE}/fulfillmentPattern/{P_VARIANT}",
                "@type": "FulfillmentPatternRef",
            },
            "ponrMilestone": "Construction complete",
        }
    ]
    variants = env.dsql.tables["service_catalog_archetype_variant"]
    assert len(variants) == 1
    assert variants[0]["archetype_id"] == created["id"]
    assert variants[0]["position"] == 0
    assert variants[0]["pattern_id"] == P_VARIANT
    assert variants[0]["ponr_milestone_override"] == "Construction complete"
    assert variants[0]["condition"] == [{"modifier": "buildRequired", "value": "yes"}]


def test_service_catalog__create__missing_idempotency_key_is_400(env: Env) -> None:
    before = env.snapshot()
    status, body, _ = env.post(_archetype_body(), key=None)
    body = _assert_rejected(
        env, before, 0, (status, body, {}), 400, reason="MissingIdempotencyKey"
    )
    assert body["code"] == "400"


def test_service_catalog__create__idempotent_replay_returns_original_result(
    env: Env,
) -> None:
    body = _archetype_body()
    first = env.post(body, key="key-1")
    second = env.post(body, key="key-1")
    assert first[0] == second[0] == 201
    assert first[1]["id"] == second[1]["id"]
    assert len(env.archetype_rows()) == 1
    assert len(env.audit_records()) == 1
    assert len(env.outbox_rows()) == 1
    assert len(env.publisher.published) == 1


def test_service_catalog__create__different_key_same_code_is_409_naming_existing(
    env: Env,
) -> None:
    first_status, first_body, _ = env.post(_archetype_body(), key="key-1")
    assert first_status == 201
    before = env.snapshot()
    status, body, _ = env.post(_archetype_body(), key="key-2")
    _assert_rejected(
        env,
        before,
        1,
        (status, body, {}),
        409,
        reason="StateConflict",
        needles=("ship-and-bill", first_body["id"]),
    )
    assert len(env.archetype_rows()) == 1


def test_service_catalog__create__failed_command_does_not_consume_key(env: Env) -> None:
    bad = _archetype_body(pattern={"id": P_DRAFT}, ponrMilestone="Service activated")
    first = env.post(bad, key="key-retry")
    assert first[0] == 400
    status, body, _ = env.post(_archetype_body(), key="key-retry")
    assert status == 201
    assert body["status"] == "active"
    assert len(env.archetype_rows()) == 1
    assert len(env.audit_records()) == 1


def test_service_catalog__create__duplicate_code_is_409_naming_existing(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="pure-service", pattern_id=P_SERVICE, ponr_milestone="Service activated"
    )
    before = env.snapshot()
    status, body, _ = env.post(
        _archetype_body(
            code="pure-service",
            pattern={"id": P_MAIN},
            ponrMilestone="Delivery confirmed",
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, body, {}),
        409,
        reason="StateConflict",
        needles=("pure-service", existing["id"]),
    )
    assert len(env.archetype_rows()) == 1


def test_service_catalog__create__guard_row_upserted_first_in_transaction(
    env: Env,
) -> None:
    status, _, _ = env.post(_archetype_body())
    assert status == 201
    executed = env.dsql.executed
    assert executed, "the write transaction must issue SQL"
    guard_index = next(
        i
        for i, (sql, _) in enumerate(executed)
        if sql.startswith("INSERT INTO service_catalog_registry_guard")
    )
    first_definition_write = next(
        i
        for i, (sql, _) in enumerate(executed)
        if sql.startswith(
            (
                "INSERT INTO service_catalog_archetype ",
                "INSERT INTO service_catalog_archetype_variant",
                "INSERT INTO service_catalog_audit_record",
                "INSERT INTO service_catalog_outbox",
            )
        )
    )
    assert guard_index < first_definition_write
    guard = env.dsql.tables["service_catalog_registry_guard"]
    assert len(guard) == 1
    assert guard[0]["guard_key"] == "archetype-registry"


def test_service_catalog__create__retry_revalidates_against_the_winner(
    env: Env,
) -> None:
    winner_row = {
        "id": "12345678-1234-4234-8234-123456789012",
        "code": "ship-and-bill",
        "name": "Winner",
        "description": None,
        "status": "active",
        "pattern_id": P_MAIN,
        "ponr_milestone": "Delivery confirmed",
        "applicable_modifiers": ["billingModel"],
        "created_by": "winner",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    dsql = _RetryOnceDSQL(winner_row)
    env.use_dsql(dsql)
    status, body, _ = env.post(_archetype_body())
    assert status == 409
    assert body["reason"] == "StateConflict"
    assert "ship-and-bill" in body["message"]
    assert winner_row["id"] in body["message"]
    assert dsql.conflicts == 1
    assert len(dsql.tables.get("service_catalog_archetype", [])) == 1
    assert dsql.tables.get("service_catalog_audit_record", []) == []
    assert dsql.tables.get("service_catalog_outbox", []) == []
    assert env.publisher.published == []


def test_service_catalog__create__occ_exhaustion_is_503_with_nothing_stored(
    env: Env,
) -> None:
    dsql = _AlwaysConflictDSQL()
    env.use_dsql(dsql)
    status, body, _ = env.post(_archetype_body())
    assert status == 503
    assert body["reason"] == "ServiceUnavailable"
    assert dsql.tables.get("service_catalog_archetype", []) == []
    assert dsql.tables.get("service_catalog_audit_record", []) == []
    assert dsql.tables.get("service_catalog_outbox", []) == []
    assert dsql.tables.get("service_catalog_registry_guard", []) == []
    assert env.publisher.published == []


# ==========================================================================
# Create — closed payload validation (400 naming the key/item)
# ==========================================================================


@pytest.mark.parametrize(
    "key",
    ["status", "id", "href", "created_by", "createdAt", "updatedAt", "@type", "bogus"],
)
def test_service_catalog__create__closed_payload_rejects_unknown_and_server_keys(
    env: Env, key: str
) -> None:
    before = env.snapshot()
    body = _archetype_body(**{key: "x"})
    status, response, _ = env.post(body)
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(key,),
    )


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"description": None}, "description"),
        ({"pattern": None}, "pattern"),
        ({"name": None}, "name"),
        ({"applicableModifiers": None}, "applicableModifiers"),
        (
            {
                "patternVariants": [
                    {
                        "condition": [{"modifier": "install", "value": None}],
                        "pattern": {"id": P_VARIANT},
                    }
                ]
            },
            "value",
        ),
    ],
)
def test_service_catalog__create__rejects_null_values_naming_field(
    env: Env, overrides: dict[str, Any], needle: str
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(_archetype_body(**overrides))
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(needle,),
    )


@pytest.mark.parametrize(
    "missing",
    ["code", "name", "pattern", "ponrMilestone", "applicableModifiers"],
)
def test_service_catalog__create__missing_required_fields_are_400_naming_field(
    env: Env, missing: str
) -> None:
    body = _archetype_body()
    del body[missing]
    before = env.snapshot()
    status, response, _ = env.post(body)
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(missing,),
    )


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"name": "x" * 257}, "name"),
        ({"description": "x" * 2001}, "description"),
        ({"code": "Ship-and-Bill"}, "code"),
        ({"code": "a" * 65}, "code"),
        ({"code": "1leading-digit"}, "code"),
        ({"applicableModifiers": []}, "applicableModifiers"),
        ({"applicableModifiers": ["install", "install"]}, "applicableModifiers"),
        ({"applicableModifiers": [f"m{i}" for i in range(21)]}, "applicableModifiers"),
        ({"patternVariants": [_variant_body()] * 21}, "patternVariants"),
        ({"ponrMilestone": "x" * 201}, "ponrMilestone"),
        (
            {
                "applicableModifiers": ["install"],
                "patternVariants": [
                    {
                        "condition": [{"modifier": "install", "value": "pro"}],
                        "pattern": {"id": P_MAIN, "bogus": 1},
                    }
                ],
            },
            "bogus",
        ),
    ],
)
def test_service_catalog__create__bounds_lengths_and_arrays_are_400_naming_field(
    env: Env, overrides: dict[str, Any], needle: str
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(_archetype_body(**overrides))
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(needle,),
    )


# ==========================================================================
# Create — rules 4a-4g validation
# ==========================================================================


def test_service_catalog__create__draft_base_pattern_is_400_naming_pattern_and_state(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(pattern={"id": P_DRAFT}, ponrMilestone="Service activated")
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_DRAFT, "draft"),
    )


def test_service_catalog__create__unknown_base_pattern_is_400_naming_pattern(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(_archetype_body(pattern={"id": UNKNOWN_PATTERN}))
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(UNKNOWN_PATTERN,),
    )


def test_service_catalog__create__retired_variant_pattern_is_400_naming_pattern_and_state(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "buildRequired"],
            patternVariants=[
                _variant_body(pattern_id=P_RETIRED, ponr_milestone="Delivery confirmed")
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_RETIRED, "retired"),
    )


def test_service_catalog__create__pattern_without_ponr_step_is_400_naming_pattern(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(pattern={"id": P_NO_PONR}, ponrMilestone="Delivery confirmed")
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_NO_PONR, "PONR"),
    )


def test_service_catalog__create__pattern_with_two_ponr_steps_is_400_naming_steps(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(pattern={"id": P_TWO_PONR}, ponrMilestone="One")
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_TWO_PONR, "a", "b"),
    )


def test_service_catalog__create__unnamed_ponr_step_is_400_naming_pattern_and_step(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(pattern={"id": P_UNNAMED}, ponrMilestone="Any")
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_UNNAMED, "a", "name"),
    )


def test_service_catalog__create__default_milestone_mismatch_is_400_naming_all(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(_archetype_body(ponrMilestone="Install scheduled"))
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("Install scheduled", P_MAIN, "Delivery confirmed"),
    )


def test_service_catalog__create__variant_inherits_default_and_mismatches_400(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "buildRequired"],
            patternVariants=[_variant_body(ponr_milestone=None)],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("Delivery confirmed", P_VARIANT, "Variant 0", "Construction complete"),
    )


def test_service_catalog__create__variant_override_mismatch_is_400_naming_all(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "buildRequired"],
            patternVariants=[_variant_body(ponr_milestone="Install scheduled")],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("Install scheduled", P_VARIANT, "Variant 0", "Construction complete"),
    )


def test_service_catalog__create__unknown_and_retired_applicable_modifiers_400(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(applicableModifiers=["billingModel", "magic"])
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("magic",),
    )
    status, response, _ = env.post(
        _archetype_body(applicableModifiers=["billingModel", "surgeProtection"])
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("surgeProtection", "retired"),
    )


def test_service_catalog__create__non_applicable_condition_modifier_400(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel"],
            patternVariants=[
                _variant_body(condition=[{"modifier": "delivery", "value": "onNet"}])
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("delivery", "ship-and-bill"),
    )


def test_service_catalog__create__integer_condition_modifier_is_400(env: Env) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "quantitySeat"],
            patternVariants=[
                _variant_body(condition=[{"modifier": "quantitySeat", "value": "5"}])
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("quantitySeat",),
    )


def test_service_catalog__create__disallowed_condition_value_is_400(env: Env) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "install"],
            patternVariants=[
                _variant_body(condition=[{"modifier": "install", "value": "sneaky"}])
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("install", "sneaky"),
    )


def test_service_catalog__create__empty_and_duplicate_condition_are_400(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "install"],
            patternVariants=[_variant_body(condition=[])],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("condition",),
    )

    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "install"],
            patternVariants=[
                _variant_body(
                    condition=[
                        {"modifier": "install", "value": "pro"},
                        {"modifier": "install", "value": "self"},
                    ]
                )
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("install", "more than once"),
    )


def test_service_catalog__create__overlapping_conditions_is_400_naming_both(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            applicableModifiers=["billingModel", "buildRequired", "delivery"],
            patternVariants=[
                _variant_body(
                    condition=[{"modifier": "buildRequired", "value": "yes"}]
                ),
                _variant_body(condition=[{"modifier": "delivery", "value": "offNet"}]),
            ],
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("buildRequired=yes", "delivery=offNet", "can both match"),
    )


def test_service_catalog__create__reserved_pattern_is_400_naming_pattern_and_other(
    env: Env,
) -> None:
    env.seed_archetype(
        code="pure-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
    )
    before = env.snapshot()
    status, response, _ = env.post(
        _archetype_body(
            code="ship-and-bill",
            pattern={"id": P_SERVICE},
            ponrMilestone="Service activated",
        )
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_SERVICE, "pure-service"),
    )


# ==========================================================================
# Patch — content edits, no peer read, no event, audit diffs
# ==========================================================================


def test_service_catalog__patch__description_edit_no_peer_no_event_with_fields(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="ship-and-bill", name="Ship & Bill", description="old"
    )
    status, body, _ = env.patch(
        existing["id"],
        {"description": "Hardware-only sale fulfilled by shipment and billing."},
        query="fields=description",
        headers={"X-Correlation-Id": "corr-edit"},
    )
    assert status == 200
    assert (
        body["description"] == "Hardware-only sale fulfilled by shipment and billing."
    )
    assert "updatedAt" not in body
    assert body["code"] == "ship-and-bill"
    assert body["name"] == "Ship & Bill"
    assert body["status"] == "active"
    assert body["pattern"]["id"] == P_MAIN
    assert body["ponrMilestone"] == "Delivery confirmed"
    assert body["applicableModifiers"] == ["billingModel"]
    # Content-only edit: no peer call, no event, one audit updated row.
    assert env.catalog.calls == []
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    audits = env.audit_records()
    assert len(audits) == 1
    record = audits[0]
    assert record["action"] == "updated"
    assert record["environment"] == "dev"
    assert record["correlation_id"] == "corr-edit"
    assert record["actor_id"] == SERVICE_DESIGNER.subject
    assert record["old_values"] == {"description": "old"}
    assert record["new_values"] == {
        "description": "Hardware-only sale fulfilled by shipment and billing."
    }


def test_service_catalog__patch__name_edit_audited_with_prior_new_and_correlation(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill", name="Ship & Bill")
    status, body, _ = env.patch(
        existing["id"],
        {"name": "Ship and Bill"},
        headers={"X-Correlation-Id": "corr-7"},
    )
    assert status == 200
    assert body["name"] == "Ship and Bill"
    assert env.catalog.calls == []
    assert env.outbox_rows() == []
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["action"] == "updated"
    assert audits[0]["actor_id"] == SERVICE_DESIGNER.subject
    assert audits[0]["correlation_id"] == "corr-7"
    assert audits[0]["old_values"] == {"name": "Ship & Bill"}
    assert audits[0]["new_values"] == {"name": "Ship and Bill"}


def test_service_catalog__patch__sets_description_to_null_rejected_and_partial_edit_nulls_400(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"description": None})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("description",),
    )
    status, response, _ = env.patch(existing["id"], {"name": None})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("name",),
    )


# ==========================================================================
# Patch — state rules, retirement, events
# ==========================================================================


def test_service_catalog__patch__same_status_reapplication_is_noop_200_no_event(
    env: Env,
) -> None:
    active = env.seed_archetype(code="ship-and-bill")
    status, body, _ = env.patch(active["id"], {"status": "active"})
    assert status == 200
    assert body["status"] == "active"
    assert env.catalog.calls == []
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    assert env.audit_records() == []

    retired = env.seed_archetype(code="legacy", status="retired")
    status, body, _ = env.patch(retired["id"], {"status": "retired"})
    assert status == 200
    assert body["status"] == "retired"
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    assert env.audit_records() == []


def test_service_catalog__patch__empty_patch_is_noop_200_no_event(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    status, body, _ = env.patch(existing["id"], {})
    assert status == 200
    assert body["code"] == "ship-and-bill"
    assert env.catalog.calls == []
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    assert env.audit_records() == []


def test_service_catalog__patch__retirement_emits_exactly_one_event_and_audit(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="ship-and-bill", name="Ship & Bill", description="desc"
    )
    status, body, _ = env.patch(
        existing["id"],
        {"status": "retired"},
        headers={
            "Authorization": SENTINEL_TOKEN,
            "X-Correlation-Id": "corr-retire",
        },
    )
    assert status == 200
    assert body["status"] == "retired"
    assert body["code"] == "ship-and-bill"
    # Peer read happened (retirement is guarded) with forwarded caller token/headers.
    assert len(env.catalog.calls) == 1
    call = env.catalog.calls[0]
    assert call["archetype"] == "ship-and-bill"
    assert call["authorization"] == SENTINEL_TOKEN
    assert call["correlation_id"] == "corr-retire"
    # Exactly one outbox row and one published event.
    rows = env.outbox_rows()
    assert len(rows) == 1
    assert rows[0]["event_type"] == "ArchetypeStateChangeEvent"
    assert rows[0]["aggregate_id"] == existing["id"]
    envelopes = env.publisher.published
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["id"] == rows[0]["id"]
    assert envelope["type"] == "galaxy.service-catalog.ArchetypeStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["subject"] == existing["id"]
    assert envelope["correlationid"] == "corr-retire"
    assert "orderid" not in envelope
    assert envelope["data"]["event"]["archetype"] == {
        "id": existing["id"],
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "status": "retired",
    }
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["action"] == "lifecycleTransition"
    assert audits[0]["environment"] == "dev"
    assert audits[0]["old_values"] == {"lifecycleStatus": "active"}
    assert audits[0]["new_values"] == {"lifecycleStatus": "retired"}
    assert audits[0]["correlation_id"] == "corr-retire"
    # Guard upsert is the first write of the retirement transaction.
    executed = env.dsql.executed
    guard_index = next(
        i
        for i, (sql, _) in enumerate(executed)
        if sql.startswith("INSERT INTO service_catalog_registry_guard")
    )
    retire_index = next(
        i for i, (sql, _) in enumerate(executed) if "SET status = 'retired'" in sql
    )
    assert guard_index < retire_index

    # Retired definitions stay readable and appear in the unfiltered collection.
    get_status, read, _ = env.get(existing["id"])
    assert get_status == 200 and read["status"] == "retired"
    list_status, listing, _ = env.list()
    assert list_status == 200 and any(item["id"] == existing["id"] for item in listing)

    # Repeating the retirement is a no-op: no second event or audit row.
    status, body, _ = env.patch(existing["id"], {"status": "retired"})
    assert status == 200 and body["status"] == "retired"
    assert len(env.outbox_rows()) == 1
    assert len(env.publisher.published) == 1
    assert len(env.audit_records()) == 1


def test_service_catalog__patch__retirement_with_content_edit_event_carries_new_name(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill", name="Ship & Bill")
    status, body, _ = env.patch(
        existing["id"], {"name": "Ship and Bill", "status": "retired"}
    )
    assert status == 200
    assert body["name"] == "Ship and Bill"
    assert body["status"] == "retired"
    envelope = env.publisher.published[0]
    assert envelope["data"]["event"]["archetype"]["name"] == "Ship and Bill"
    assert envelope["data"]["event"]["archetype"]["status"] == "retired"
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["action"] == "lifecycleTransition"
    assert audits[0]["old_values"] == {
        "name": "Ship & Bill",
        "lifecycleStatus": "active",
    }
    assert audits[0]["new_values"] == {
        "name": "Ship and Bill",
        "lifecycleStatus": "retired",
    }


def test_service_catalog__patch__reactivation_is_409_naming_retired_archetype(
    env: Env,
) -> None:
    retired = env.seed_archetype(code="legacy-dial-up", status="retired")
    before = env.snapshot()
    status, response, _ = env.patch(retired["id"], {"status": "active"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        409,
        reason="StateConflict",
        needles=("legacy-dial-up", "retired"),
    )
    assert env.catalog.calls == [], "state rules are evaluated before the peer read"
    assert env.dsql.tables["service_catalog_archetype"][0]["status"] == "retired"


def test_service_catalog__patch__retirement_referenced_by_active_spec_is_409_naming_spec(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["install", "billingModel"],
    )
    spec_id = "6b1c2d3e-0000-4000-8000-000000000010"
    env.catalog.views = (
        _enumerated_spec(
            spec_id,
            "managed-hardware-service",
            install="pro",
            billingModel="flatRecurring",
        ),
    )
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"status": "retired"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        409,
        reason="StateConflict",
        needles=(spec_id, "managed-hardware-service"),
    )
    assert env.catalog.calls[0]["archetype"] == "managed-hardware-service"
    assert env.archetype_rows()[0]["status"] == "active"


def test_service_catalog__patch__edit_invalidating_active_spec_is_409_naming_spec(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["install", "billingModel"],
    )
    spec_id = "6b1c2d3e-0000-4000-8000-000000000011"
    env.catalog.views = (
        _enumerated_spec(
            spec_id,
            "managed-hardware-service",
            install="pro",
            billingModel="flatRecurring",
        ),
    )
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"], {"applicableModifiers": ["install"]}
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        409,
        reason="StateConflict",
        needles=(spec_id, "billingModel"),
    )
    assert env.archetype_rows()[0]["applicable_modifiers"] == [
        "install",
        "billingModel",
    ]


def test_service_catalog__patch__active_spec_in_another_environment_blocks_edit(
    env: Env,
) -> None:
    # The peer read is all-environment (no environment filter); the spec view's
    # environment is not part of the guard input, so prod specs block alike.
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["install", "billingModel"],
    )
    prod_spec = "6b1c2d3e-0000-4000-8000-000000000012"
    env.catalog.views = (
        _enumerated_spec(
            prod_spec,
            "managed-hardware-service",
            install="pro",
            billingModel="flatRecurring",
        ),
    )
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"], {"applicableModifiers": ["install"]}
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        409,
        reason="StateConflict",
        needles=(prod_spec,),
    )


def test_service_catalog__patch__peer_failure_is_503_naming_product_catalog_nothing_written(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["install", "billingModel"],
    )
    env.catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="product-catalog is unavailable (timed out)",
    )
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"status": "retired"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        503,
        reason="UpstreamUnavailable",
        needles=("product-catalog",),
    )
    status, response, _ = env.patch(
        existing["id"], {"applicableModifiers": ["install"]}
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        503,
        reason="UpstreamUnavailable",
        needles=("product-catalog",),
    )
    assert env.dsql.tables.get("service_catalog_registry_guard", []) == []
    assert env.archetype_rows()[0]["status"] == "active"


def test_service_catalog__patch__unexpected_peer_error_also_fails_closed_503(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["install", "billingModel"],
    )
    env.catalog.raises = RuntimeError("peer exploded")
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"status": "retired"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        503,
        reason="UpstreamUnavailable",
        needles=("product-catalog",),
    )


def test_service_catalog__patch__publish_failure_is_absorbed_response_still_200(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    env.publisher.raises = RuntimeError("hub unavailable")
    status, body, _ = env.patch(existing["id"], {"status": "retired"})
    assert status == 200
    assert body["status"] == "retired"
    assert len(env.outbox_rows()) == 1
    assert env.publisher.published == []
    # The outbox row stays unpublished for the sweeper.
    assert env.outbox_rows()[0].get("published_at") is None


# ==========================================================================
# Patch — guarded field edits (peer read + revalidation)
# ==========================================================================


def test_service_catalog__patch__guarded_applicable_modifiers_edit_forwards_peer_and_audits(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="pure-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["billingModel"],
    )
    status, body, _ = env.patch(
        existing["id"],
        {"applicableModifiers": ["billingModel", "install"]},
        headers={
            "Authorization": SENTINEL_TOKEN,
            "X-Correlation-Id": "corr-edit",
            "traceparent": TRACEPARENT,
        },
    )
    assert status == 200
    assert body["applicableModifiers"] == ["billingModel", "install"]
    assert len(env.catalog.calls) == 1
    call = env.catalog.calls[0]
    assert call["archetype"] == "pure-service"
    assert call["authorization"] == SENTINEL_TOKEN
    assert call["correlation_id"] == "corr-edit"
    assert call["traceparent"] == TRACEPARENT
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["action"] == "updated"
    assert audits[0]["old_values"] == {"applicableModifiers": ["billingModel"]}
    assert audits[0]["new_values"] == {
        "applicableModifiers": ["billingModel", "install"]
    }


def test_service_catalog__patch__guarded_variant_edit_stores_variant_and_audits(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["billingModel", "buildRequired"],
    )
    status, body, _ = env.patch(
        existing["id"],
        {"patternVariants": [_variant_body()]},
    )
    assert status == 200
    assert body["patternVariants"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert body["patternVariants"][0]["ponrMilestone"] == "Construction complete"
    assert len(env.catalog.calls) == 1
    assert env.outbox_rows() == []
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["action"] == "updated"
    assert audits[0]["old_values"] == {"patternVariants": []}
    assert audits[0]["new_values"]["patternVariants"][0]["pattern"] == P_VARIANT
    assert env.dsql.tables["service_catalog_archetype_variant"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]


def test_service_catalog__patch__guarded_milestone_edit_revalidates_and_rejects_mismatch(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    env.catalog.views = ()
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"], {"ponrMilestone": "Install scheduled"}
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("Install scheduled", P_MAIN, "Delivery confirmed"),
    )
    assert len(env.catalog.calls) == 1


def test_service_catalog__patch__guarded_pattern_edit_reserved_is_400_naming_other(
    env: Env,
) -> None:
    env.seed_archetype(
        code="other-archetype",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
    )
    existing = env.seed_archetype(code="ship-and-bill")
    env.catalog.views = ()
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"],
        {"pattern": {"id": P_SERVICE}, "ponrMilestone": "Service activated"},
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_SERVICE, "other-archetype"),
    )
    assert len(env.catalog.calls) == 1
    assert (
        env.archetype_rows()[
            next(
                i
                for i, row in enumerate(env.archetype_rows())
                if row["code"] == "ship-and-bill"
            )
        ]["pattern_id"]
        == P_MAIN
    )


def test_service_catalog__patch__guarded_variant_retired_pattern_is_400(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["billingModel", "buildRequired"],
    )
    env.catalog.views = ()
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"],
        {
            "patternVariants": [
                _variant_body(
                    pattern_id=P_RETIRED,
                    ponr_milestone="Service activated",
                )
            ]
        },
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(P_RETIRED, "retired"),
    )
    assert len(env.catalog.calls) == 1


def test_service_catalog__patch__guarded_variant_condition_integer_is_400(
    env: Env,
) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["billingModel", "quantitySeat"],
    )
    env.catalog.views = ()
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"],
        {
            "patternVariants": [
                _variant_body(condition=[{"modifier": "quantitySeat", "value": "5"}])
            ]
        },
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("quantitySeat",),
    )


# ==========================================================================
# Patch — payload validation and 404/400 handling
# ==========================================================================


def test_service_catalog__patch__immutable_code_is_400_naming_code(env: Env) -> None:
    existing = env.seed_archetype(code="pure-service")
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"code": "pure"})
    body = _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("code", "immutable"),
    )
    assert "pure-service" == env.archetype_rows()[0]["code"]
    assert env.catalog.calls == []
    assert body["code"] == "400"


@pytest.mark.parametrize(
    "key", ["bogus", "id", "href", "createdAt", "updatedAt", "created_by"]
)
def test_service_catalog__patch__unknown_keys_are_400_naming_key(
    env: Env, key: str
) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {key: "x"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=(key,),
    )
    assert env.catalog.calls == []


def test_service_catalog__patch__invalid_status_is_400_naming_status(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.patch(existing["id"], {"status": "bogus"})
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("status",),
    )
    assert env.catalog.calls == []


def test_service_catalog__patch__unknown_and_malformed_id_are_404(env: Env) -> None:
    before = env.snapshot()
    for archetype_id in ("ar-does-not-exist", UNKNOWN_UUID):
        status, body, _ = env.patch(archetype_id, {"description": "x"})
        assert status == 404
        assert body["code"] == "404" and body["reason"] == "NotFound"
    env.assert_unchanged(before)
    assert env.vp.calls, "Cedar runs before the id is canonicalised"


def test_service_catalog__patch__invalid_fields_is_400(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"], {"description": "x"}, query="fields=bogus"
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("bogus",),
    )


def test_service_catalog__patch__guarded_fields_do_not_trigger_peer_for_content_only(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill", description=None)
    # A combined name + description edit (content-only) must not read the peer.
    status, body, _ = env.patch(
        existing["id"], {"name": "Renamed", "description": "Documented"}
    )
    assert status == 200
    assert body["name"] == "Renamed" and body["description"] == "Documented"
    assert env.catalog.calls == []
    assert env.outbox_rows() == []
    assert env.publisher.published == []
    audits = env.audit_records()
    assert len(audits) == 1
    assert audits[0]["old_values"] == {"name": "ship-and-bill", "description": None}
    assert audits[0]["new_values"] == {"name": "Renamed", "description": "Documented"}


def test_service_catalog__create__malformed_pattern_id_is_400_naming_pattern(
    env: Env,
) -> None:
    before = env.snapshot()
    status, response, _ = env.post(_archetype_body(pattern={"id": "not-a-uuid"}))
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("not-a-uuid", "Fulfillment pattern"),
    )


def test_service_catalog__patch__malformed_pattern_id_is_400_naming_pattern(
    env: Env,
) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.patch(
        existing["id"],
        {"pattern": {"id": "not-a-uuid"}, "ponrMilestone": "Delivery confirmed"},
    )
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("not-a-uuid", "Fulfillment pattern"),
    )
    assert len(env.catalog.calls) == 1


def test_service_catalog__patch__payload_bounds_are_400_naming_field(env: Env) -> None:
    existing = env.seed_archetype(
        code="managed-hardware-service",
        pattern_id=P_SERVICE,
        ponr_milestone="Service activated",
        applicable_modifiers=["billingModel", "install"],
    )
    before = env.snapshot()
    for overrides, needle in (
        ({"description": "x" * 2001}, "description"),
        ({"applicableModifiers": []}, "applicableModifiers"),
        ({"applicableModifiers": ["install", "install"]}, "applicableModifiers"),
    ):
        status, response, _ = env.patch(existing["id"], overrides)
        _assert_rejected(
            env,
            before,
            0,
            (status, response, {}),
            400,
            reason="InvalidInput",
            needles=(needle,),
        )
    assert env.catalog.calls == [], "payload validation precedes the peer read"


def test_service_catalog__get__invalid_fields_is_400(env: Env) -> None:
    existing = env.seed_archetype(code="ship-and-bill")
    before = env.snapshot()
    status, response, _ = env.get(existing["id"], query="fields=bogus")
    _assert_rejected(
        env,
        before,
        0,
        (status, response, {}),
        400,
        reason="InvalidInput",
        needles=("bogus",),
    )
