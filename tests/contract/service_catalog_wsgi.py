"""WSGI adapter that serves the service-catalog Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``service_catalog.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/service-catalog.yaml`` without AWS or a
running server (the ``product_catalog_wsgi.py`` pattern).

The harness runs a *healthy service-designer* configuration by default:

- a verified **serviceDesigner** caller is injected in place of JWT verification
  (the JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites (see README.md);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts ``EXPLICIT_DENY``
  (→ 403) and a raise (→ 503 fail closed) for the explicit shape tests;
- DSQL is the service's in-memory work-function store
  (``services/service-catalog/tests/memstore.py``, loaded under a unique module
  name so it cannot collide with other harnesses), seeded with a small
  inventory: an active CFS with a constrained characteristic and an attached
  published pattern, an active RFS, a draft CFS, a test RFS (the
  activation/event path), a published pattern v1 (with a matching dry-run
  record) and a draft pattern v2, plus one active decomposition rule;
- the product-catalog port is a fake (``set_product`` / ``set_product_error``)
  serving one product specification version with the ``bandwidthMbps``
  characteristic and CFS/RFS links;
- known systems are ``cosmos,oso,nrm,cpq`` (the stack default);
- the transition sink is the **real** ``OutboxSink`` over a fake hub publisher,
  so the event leg (envelope invariants, outbox rows) is asserted from the
  collected envelopes;
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  is faked, so the M2M token path is not exercised here; it is covered by
  ``services/service-catalog/tests/test_m2m.py``);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's module-scoped fixture (its own table name, isolated from the
  other harnesses');
- the reference-data registry (add-reference-data-management) runs on the
  stub DB's reference-data fake (``_HarnessDB`` routes the
  ``service_catalog_reference_data`` / ``service_catalog_outbox`` SQL to
  ``sc_reference_data_fakedb.ReferenceDSQL``), so the four ``referenceData``
  routes are exercised with real read-your-write semantics, the
  ``UNIQUE (type, code)`` 23505 → 409 path and transactional outbox rows
  (assert via ``reference_dsql()``).
"""

from __future__ import annotations

import base64
import http
import importlib.util
import io
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only ``fakedb`` and
# ``memstore`` are loaded below under UNIQUE module names: both this service
# and event-hub ship a ``tests/fakedb.py``, and whichever harness is imported
# first caches ``sys.modules["service_catalog_fakedb"]`` — a plain ``import fakedb`` would
# collide in one pytest process.
sys.path.insert(0, str(ROOT / "services" / "service-catalog" / "src"))

# Environment the handlers read at import — set BEFORE importing service_catalog.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-service-catalog-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-service-catalog-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-service-catalog-contract")
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake and work-function store under unique
# module names (see the comment above — a plain ``import fakedb`` collides
# with event-hub's, which an earlier harness may already have cached).
_fakedb_path = (
    ROOT / "services" / "service-catalog" / "tests" / "service_catalog_fakedb.py"
)
_fakedb_spec = importlib.util.spec_from_file_location(
    "service_catalog_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
sys.modules["service_catalog_contract_fakedb"] = _fakedb
_fakedb_spec.loader.exec_module(_fakedb)

# The reference-data SQL fake (add-reference-data-management): the service's
# own ``sc_reference_data_fakedb.ReferenceDSQL``, loaded under a unique module
# name like the fakes above. The harness's stub DB routes the
# ``service_catalog_reference_data`` / ``service_catalog_outbox`` vocabulary
# to it (see :class:`_HarnessDB`) — without it the reference-data handlers'
# raw SQL hit the vacuous ScriptedDB answers and POST /referenceData 500'd
# (the post-INSERT reload found no row).
_ref_fakedb_path = (
    ROOT / "services" / "service-catalog" / "tests" / "sc_reference_data_fakedb.py"
)
_ref_fakedb_spec = importlib.util.spec_from_file_location(
    "service_catalog_contract_ref_fakedb", _ref_fakedb_path
)
assert _ref_fakedb_spec is not None and _ref_fakedb_spec.loader is not None
_ref_fakedb = importlib.util.module_from_spec(_ref_fakedb_spec)
_ref_fakedb_spec.loader.exec_module(_ref_fakedb)

_memstore_path = ROOT / "services" / "service-catalog" / "tests" / "memstore.py"
_memstore_spec = importlib.util.spec_from_file_location(
    "service_catalog_contract_memstore", _memstore_path
)
assert _memstore_spec is not None and _memstore_spec.loader is not None
_memstore = importlib.util.module_from_spec(_memstore_spec)
# ``memstore`` does ``from fakedb import Provider, ScriptedDB`` at module
# level; resolve that to THIS service's fakedb for the duration of the exec
# (another harness may have cached a different ``fakedb`` in sys.modules).
_previous_fakedb = sys.modules.get("service_catalog_fakedb")
sys.modules["service_catalog_fakedb"] = _fakedb
try:
    _memstore_spec.loader.exec_module(_memstore)
finally:
    if _previous_fakedb is None:
        sys.modules.pop("service_catalog_fakedb", None)
    else:
        sys.modules["service_catalog_fakedb"] = _previous_fakedb

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_fulfillment_dsl.canonical import canonical_document
from service_catalog import deps, router
from service_catalog import seed as seed_module
from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The verified serviceDesigner caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
SERVICE_DESIGNER_CALLER = Caller(
    kind="user", subject="sd-contract-sub", roles=("serviceDesigner",)
)

#: A customer project manager (reads are authentication-only).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
SPEC_CFS_ACTIVE_ID = uuid.UUID("5a1c2d3e-0000-4000-8000-000000000001")
SPEC_RFS_ACTIVE_ID = uuid.UUID("5a1c2d3e-0000-4000-8000-000000000002")
SPEC_DRAFT_ID = uuid.UUID("5a1c2d3e-0000-4000-8000-000000000003")
SPEC_TEST_ID = uuid.UUID("5a1c2d3e-0000-4000-8000-000000000004")
PATTERN_PUBLISHED_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000001")
PATTERN_DRAFT_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000002")
#: Registry-contract fixture patterns (add-archetype-registry, task 8.1): a
#: published pattern with one named PONR step per milestone, plus the
#: validation negative cases (no PONR, two PONR, unnamed PONR, retired).
PATTERN_DELIVERY_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000003")
PATTERN_CONSTRUCTION_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000004")
PATTERN_BUILD_APPROVED_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000005")
PATTERN_NO_PONR_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000006")
PATTERN_TWO_PONR_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000007")
PATTERN_UNNAMED_PONR_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000008")
PATTERN_RETIRED_ID = uuid.UUID("7f1c2d3e-0000-4000-8000-000000000009")
RULE_ACTIVE_ID = uuid.UUID("8c1c2d3e-0000-4000-8000-000000000001")
PSV_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000001")
SEED_TS = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

#: The Act-1 pattern from the design (design › seed/demo content): the seeded
#: pattern content and its canonical hash.
ACT1_STEPS: list[dict[str, Any]] = [
    {
        "id": "design",
        "kind": "callSystem",
        "system": "oso",
        "operation": "createDesign",
        "completionMode": "callback",
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT5S",
            "backoffCoefficient": 2,
            "maxInterval": "PT1M",
        },
        "timeout": "P2D",
        "jeopardyAfter": "P1D",
        "ponr": False,
    },
    {
        "id": "activated",
        "kind": "waitForEvent",
        "eventType": "ServiceActivated",
        "dependsOn": ["design"],
        "retryPolicy": {
            "maxAttempts": 1,
            "initialInterval": "PT1S",
            "backoffCoefficient": 1,
            "maxInterval": "PT1S",
        },
        "timeout": "P10D",
        "jeopardyAfter": "P7D",
        "ponr": True,
    },
    {
        "id": "notify",
        "kind": "manualTask",
        "assigneeRole": "orderOperations",
        "taskType": "notifyCustomer",
        "dependsOn": ["activated"],
        "retryPolicy": {
            "maxAttempts": 1,
            "initialInterval": "PT1S",
            "backoffCoefficient": 1,
            "maxInterval": "PT1S",
        },
        "timeout": "P3D",
        "ponr": False,
    },
]
_ACT1_CANONICAL, ACT1_SHA256 = canonical_document(
    {"dslVersion": "1.0", "steps": ACT1_STEPS}
)


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW.
    """

    def __init__(self) -> None:
        self.decision = "ALLOW"
        self.raises: Exception | None = None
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
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeCatalog:
    """The product-catalog port fake (scriptable views and failures).

    Implements both port methods the registry handlers use: the single-GET
    ``get_product_spec`` (resolution) and the paged active-specification guard
    read ``list_active_product_specs`` (archetype/modifier retirement and
    guarded edits). ``error`` fails both; ``list_error`` fails only the guard
    collection read (the T-13 / F-2 failure controls). The guard read returns
    every active view whose declared archetype matches the filter — no
    environment concept exists on the port, mirroring the real client's
    all-environment query (``environment=`` is never sent).
    """

    def __init__(self) -> None:
        self.products: dict[str, ProductSpecView] = {}
        self.error: Exception | None = None
        self.list_error: Exception | None = None
        self.calls: list[str] = []
        self.list_calls: list[dict[str, Any]] = []
        self.products[str(PSV_ID)] = ProductSpecView(
            id=str(PSV_ID),
            lifecycle_status="active",
            characteristics={"bandwidthMbps": "integer"},
            service_links=(
                (str(SPEC_CFS_ACTIVE_ID), "CFS"),
                (str(SPEC_RFS_ACTIVE_ID), "RFS"),
            ),
        )

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        self.calls.append(spec_id)
        if self.error is not None:
            raise self.error
        view = self.products.get(spec_id)
        if view is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message=f"product specification version '{spec_id}' does not exist",
            )
        return view

    def list_active_product_specs(
        self,
        *,
        archetype: str | None,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ProductSpecView, ...]:
        self.list_calls.append(
            {
                "archetype": archetype,
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.error is not None:
            raise self.error
        if self.list_error is not None:
            raise self.list_error
        return tuple(
            view
            for view in self.products.values()
            if view.lifecycle_status == "active"
            and (archetype is None or view.archetype == archetype)
        )

    def set_product(self, view: ProductSpecView) -> None:
        self.products[view.id] = view

    def set_error(self, error: Exception | None) -> None:
        self.error = error

    def set_list_error(self, error: Exception | None) -> None:
        self.list_error = error


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher is faked)."""


class _HarnessDB(_fakedb.ScriptedDB):
    """The harness stub DB with reference-data/outbox SQL support.

    The reference-data handlers (add-reference-data-management) issue raw SQL
    against ``service_catalog_reference_data`` and the component outbox table
    through ``galaxy_common.db.transaction`` — they are NOT patched onto the
    MemStore like the spec/pattern/rule work functions. The base
    :class:`~service_catalog_fakedb.ScriptedDB` answers unknown SQL vacuously
    (``Result((), 1)``), which made ``POST /referenceData`` answer a contained
    500 (the post-INSERT reload found no row → ``KeyError`` in the resource
    mapper). This composite keeps every ScriptedDB behaviour (statement log,
    ``sql()``/``index_of()``/``writes()`` inspection, scripted handlers) and
    routes the reference-data vocabulary — entry table and outbox table — to
    the service's own :class:`sc_reference_data_fakedb.ReferenceDSQL` (the
    same fake the service's unit tests use), so the registry runs with real
    read-your-write semantics, ``UNIQUE (type, code)`` → 23505 and the
    transactional outbox rows are all exercised end to end.
    """

    def __init__(self) -> None:
        super().__init__()
        self.reference = _ref_fakedb.ReferenceDSQL()
        #: Every audit row the registry handlers wrote (parsed INSERT), so the
        #: integration/contract suites can assert actor, correlation id and
        #: prior/new values without a real DSQL table.
        self.audit_rows: list[dict[str, Any]] = []

    def _capture_audit(self, sql: str, params: tuple[Any, ...]) -> None:
        match = re.search(
            r"INSERT\s+INTO\s+service_catalog_audit_record\s*\(([^)]*)\)",
            sql,
            re.IGNORECASE,
        )
        if match is None:
            return
        columns = [part.strip() for part in match.group(1).split(",")]
        row: dict[str, Any] = {}
        for column, value in zip(columns, params, strict=False):
            if column in ("old_values", "new_values", "context") and isinstance(
                value, str
            ):
                try:
                    row[column] = json.loads(value)
                except ValueError:
                    row[column] = value
            else:
                row[column] = value
        self.audit_rows.append(row)

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
        if "service_catalog_reference_data" in sql or "service_catalog_outbox" in sql:
            # Record in the ScriptedDB log (``executed_sql()`` inspection)
            # with the same transaction bookkeeping, then delegate.
            p = tuple(params) if params is not None else ()
            self.executed.append((sql, p))
            if self._in_tx:
                self._pending.append((sql, p))
            return self.reference.execute(sql, params)
        if "insert into service_catalog_audit_record" in sql.lower():
            p = tuple(params) if params is not None else ()
            self.executed.append((sql, p))
            if self._in_tx:
                self._pending.append((sql, p))
            self._capture_audit(sql, p)
            return _fakedb.Result((), 1)
        return super().execute(sql, params)


class _Patcher:
    """A minimal ``monkeypatch`` stand-in (``setattr`` + undo) for the harness."""

    def __init__(self) -> None:
        self._undo: list[tuple[Any, str, Any]] = []

    def setattr(self, target: Any, name: str, value: Any) -> None:
        self._undo.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo_all(self) -> None:
        for target, name, original in reversed(self._undo):
            setattr(target, name, original)
        self._undo.clear()


def registry_ids() -> dict[str, str]:
    """The deterministic seed ids of the registry content (seed_ids())."""
    return seed_module.seed_ids()


def _seed_registry(store: _memstore.MemStore) -> None:
    """Seed the six archetypes, eight modifiers and seven published patterns.

    Uses the delivered seed catalogue constants (``service_catalog.seed``) so
    the contract and integration harnesses exercise exactly the shapes the
    service seeds: two-step callSystem patterns with a single named PONR step,
    a matching dry-run row, the eight modifier domains and the
    ``managed-hardware-service`` construction variant.
    """
    ids = seed_module.seed_ids()
    ts = SEED_TS.isoformat()
    for pattern in seed_module._SEED_PATTERNS:
        document, digest = canonical_document(
            seed_module._two_step_pattern(
                pattern["ponr_step_id"], pattern["ponr_step_name"]
            )
        )
        store.patterns[ids[pattern["key"]]] = {
            "id": ids[pattern["key"]],
            "spec_id": ids["cfs"],
            "version_number": pattern["version"],
            "name": pattern["name"],
            "description": pattern["description"],
            "lifecycle_status": "published",
            "dsl_version": "1.0",
            "step_count": len(document["steps"]),
            "content": document,
            "content_sha256": digest,
            "row_version": 0,
            "created_at": ts,
            "updated_at": ts,
        }
        store.dry_runs.add((ids[pattern["key"]], digest))
    for modifier in seed_module._SEED_MODIFIERS:
        store.insert_modifier(
            None,
            modifier_id=ids[modifier["key"]],
            code=modifier["code"],
            name=modifier["name"],
            description=None,
            effect=modifier["effect"],
            value_type=modifier["value_type"],
            minimum=modifier.get("minimum"),
            maximum=modifier.get("maximum"),
            allowed_values=list(modifier["allowed_values"]),
            created_by="seed",
        )
    for archetype in seed_module._SEED_ARCHETYPES:
        variant = archetype.get("variant")
        variants: list[dict[str, Any]] = []
        if variant is not None:
            variants.append(
                {
                    "pattern_id": ids[variant["pattern_key"]],
                    "ponr_milestone_override": variant["ponr_milestone_override"],
                    "condition": [dict(pair) for pair in variant["condition"]],
                }
            )
        store.insert_archetype(
            None,
            archetype_id=ids[archetype["key"]],
            code=archetype["code"],
            name=archetype["name"],
            description=None,
            pattern_id=ids[archetype["pattern_key"]],
            ponr_milestone=archetype["ponr_milestone"],
            applicable_modifiers=list(archetype["applicable_modifiers"]),
            created_by="seed",
            variants=variants,
        )


_FIXTURE_RETRY = {
    "maxAttempts": 1,
    "initialInterval": "PT1S",
    "backoffCoefficient": 1,
    "maxInterval": "PT1S",
}


def _fixture_step(
    step_id: str, *, name: str | None = None, ponr: bool = False
) -> dict[str, Any]:
    """One valid callSystem step for a registry fixture pattern."""
    step: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "system": "oso",
        "operation": "createDesign",
        "completionMode": "sync",
        "dependsOn": [],
        "retryPolicy": dict(_FIXTURE_RETRY),
        "timeout": "P1D",
        "ponr": ponr,
    }
    if name is not None:
        step["name"] = name
    return step


def _named_ponr_steps(step_id: str, name: str) -> list[dict[str, Any]]:
    """Two valid steps (prepare → named PONR milestone) for a fixture pattern."""
    return [
        _fixture_step("prepare"),
        _fixture_step(step_id, name=name, ponr=True),
    ]


#: ``(pattern id, lifecycle status, steps)`` registry fixture patterns.
_REGISTRY_PATTERN_FIXTURES: tuple[tuple[uuid.UUID, str, list[dict[str, Any]]], ...] = (
    (PATTERN_DELIVERY_ID, "published", _named_ponr_steps("delivery", "Delivery confirmed")),
    (PATTERN_CONSTRUCTION_ID, "published", _named_ponr_steps("construct", "Construction complete")),
    (PATTERN_BUILD_APPROVED_ID, "published", _named_ponr_steps("approve", "Build approved")),
    (
        PATTERN_NO_PONR_ID,
        "published",
        [_fixture_step("a"), _fixture_step("b")],
    ),
    (
        PATTERN_TWO_PONR_ID,
        "published",
        [
            _fixture_step("a", name="One", ponr=True),
            _fixture_step("b", name="Two", ponr=True),
        ],
    ),
    (PATTERN_UNNAMED_PONR_ID, "published", [_fixture_step("a", ponr=True)]),
    (PATTERN_RETIRED_ID, "retired", _named_ponr_steps("deliver", "Delivery confirmed")),
)


def _seed_registry_pattern_fixtures(store: _memstore.MemStore, ts: str) -> None:
    for pattern_id, status, steps in _REGISTRY_PATTERN_FIXTURES:
        document, digest = canonical_document({"dslVersion": "1.0", "steps": steps})
        store.patterns[str(pattern_id)] = {
            "id": str(pattern_id),
            "spec_id": str(SPEC_CFS_ACTIVE_ID),
            "version_number": 2,
            "name": f"Registry fixture {status}",
            "description": None,
            "lifecycle_status": status,
            "dsl_version": "1.0",
            "step_count": len(steps),
            "content": document,
            "content_sha256": digest,
            "row_version": 0,
            "created_at": ts,
            "updated_at": ts,
        }
        if status == "published":
            store.dry_runs.add((str(pattern_id), digest))


def _seed(store: _memstore.MemStore) -> None:
    """Seed the small inventory the handlers (and the contract examples) use."""
    ts = SEED_TS.isoformat()
    store.specs[str(SPEC_CFS_ACTIVE_ID)] = {
        "id": str(SPEC_CFS_ACTIVE_ID),
        "family_key": "managed-sd-wan-site",
        "family_name": "Managed SD-WAN Site",
        "version_number": 1,
        "name": "Managed SD-WAN Site",
        "description": "Customer-facing managed SD-WAN service per site.",
        "service_role": "CFS",
        "lifecycle_status": "active",
        "fulfillment_pattern_id": str(PATTERN_PUBLISHED_ID),
        "row_version": 3,
        "created_at": ts,
        "updated_at": ts,
        "environment": "dev",
        "valid_from": None,
        "valid_to": None,
        "characteristics": [
            {
                "name": "bandwidthMbps",
                "value_type": "integer",
                "required": True,
                "min_value": 10,
                "max_value": 1000,
                "allowed_values": None,
            }
        ],
    }
    store.specs[str(SPEC_RFS_ACTIVE_ID)] = {
        "id": str(SPEC_RFS_ACTIVE_ID),
        "family_key": "edge-activation",
        "family_name": "Edge Activation",
        "version_number": 1,
        "name": "Edge Activation",
        "description": None,
        "service_role": "RFS",
        "lifecycle_status": "active",
        "fulfillment_pattern_id": None,
        "row_version": 1,
        "created_at": ts,
        "updated_at": ts,
        "environment": "dev",
        "valid_from": None,
        "valid_to": None,
        "characteristics": [],
    }
    store.specs[str(SPEC_DRAFT_ID)] = {
        "id": str(SPEC_DRAFT_ID),
        "family_key": "connectivity-dia",
        "family_name": "Connectivity DIA",
        "version_number": 1,
        "name": "Connectivity DIA",
        "description": "Dedicated internet access, single site.",
        "service_role": "CFS",
        "lifecycle_status": "draft",
        "fulfillment_pattern_id": None,
        "row_version": 0,
        "created_at": ts,
        "updated_at": ts,
        "environment": "dev",
        "valid_from": None,
        "valid_to": None,
        "characteristics": [],
    }
    store.specs[str(SPEC_TEST_ID)] = {
        "id": str(SPEC_TEST_ID),
        "family_key": "edge-activation",
        "family_name": "Edge Activation",
        "version_number": 2,
        "name": "Edge Activation",
        "description": "Dedicated internet access, multi-site.",
        "service_role": "RFS",
        "lifecycle_status": "test",
        "fulfillment_pattern_id": None,
        "row_version": 1,
        "created_at": ts,
        "updated_at": ts,
        "environment": "dev",
        "valid_from": None,
        "valid_to": None,
        "characteristics": [],
    }
    store.patterns[str(PATTERN_PUBLISHED_ID)] = {
        "id": str(PATTERN_PUBLISHED_ID),
        "spec_id": str(SPEC_CFS_ACTIVE_ID),
        "version_number": 1,
        "name": "SD-WAN site fulfillment",
        "description": None,
        "lifecycle_status": "published",
        "dsl_version": "1.0",
        "step_count": 3,
        "content": _ACT1_CANONICAL,
        "content_sha256": ACT1_SHA256,
        "row_version": 4,
        "created_at": ts,
        "updated_at": ts,
    }
    store.patterns[str(PATTERN_DRAFT_ID)] = {
        "id": str(PATTERN_DRAFT_ID),
        "spec_id": str(SPEC_CFS_ACTIVE_ID),
        "version_number": 2,
        "name": "SD-WAN site fulfillment",
        "description": None,
        "lifecycle_status": "draft",
        "dsl_version": "1.0",
        "step_count": 3,
        "content": _ACT1_CANONICAL,
        "content_sha256": ACT1_SHA256,
        "row_version": 0,
        "created_at": ts,
        "updated_at": ts,
    }
    # The published pattern has a dry-run record for its current hash.
    store.dry_runs.add((str(PATTERN_PUBLISHED_ID), ACT1_SHA256))
    store.rules.append(
        {
            "id": str(RULE_ACTIVE_ID),
            "lifecycle_status": "active",
            "product_spec_id": str(PSV_ID),
            "version_number": 1,
            "condition_version": "1",
            "condition": [
                {
                    "characteristic": "bandwidthMbps",
                    "op": "between",
                    "value": {"min": 100, "max": 1000},
                }
            ],
            "row_version": 2,
            "created_at": ts,
            "updated_at": ts,
            "environment": "dev",
            "targets": [
                {
                    "spec_id": str(SPEC_CFS_ACTIVE_ID),
                    "service_role": "CFS",
                    "multiplicity": "perSite",
                    "mappings": [{"from": "bandwidthMbps", "to": "bandwidthMbps"}],
                    "product_link_check": "linked",
                },
                {
                    "spec_id": str(SPEC_RFS_ACTIVE_ID),
                    "service_role": "RFS",
                    "multiplicity": "perItem",
                    "mappings": [],
                    "product_link_check": "linked",
                },
            ],
        }
    )
    _seed_registry_pattern_fixtures(store, ts)
    _seed_registry(store)


# Module-level harness state (recreated by :func:`reset_harness`).
_store: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_catalog: _FakeCatalog | None = None
_caller: Caller = SERVICE_DESIGNER_CALLER
_patchers: list[_Patcher] = []


def _install_fakes() -> None:
    """Wire the in-memory store, policy client, publisher, catalog and secrets
    into the seams, and seed the inventory."""
    global _store, _policy, _publisher, _catalog, _caller
    for patcher in _patchers:
        patcher.undo_all()
    _patchers.clear()
    _store = _memstore.MemStore()
    _seed(_store)
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _catalog = _FakeCatalog()
    _caller = SERVICE_DESIGNER_CALLER
    patcher = _Patcher()
    _patchers.append(patcher)
    # Swap the repository work functions for the in-memory store (the same
    # patching the service's own test suite does), and give the Repository a
    # stub DB for ``galaxy_common.db.transaction``.
    _memstore.install(patcher, _store)
    stub_db = _HarnessDB()
    deps.set_provider(_fakedb.Provider(stub_db))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_catalog(_catalog)
    deps.set_known_systems(
        ConfigKnownSystems(frozenset({"cosmos", "oso", "nrm", "cpq"}))
    )
    # No sink injection: ``deps._sink_for`` then builds the REAL OutboxSink per
    # request and registers it as the unit-of-work listener, so the event leg
    # (one envelope per transition, published after commit) is exercised end to
    # end through the fake publisher below.
    deps.set_secrets(_FakeSecrets())


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded store, policy, publisher) so
    every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    specifications, outbox rows, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on run order.
    """
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the mutation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_caller(caller: Caller | None) -> None:
    """The verified caller every subsequent request runs as (shape tests)."""
    global _caller
    _caller = caller


def set_product(view: ProductSpecView) -> None:
    """Script a product specification version the rule logic can reference."""
    assert _catalog is not None
    _catalog.set_product(view)


def set_product_error(error: Exception | None) -> None:
    """Script a product-catalog failure (→ 503 UpstreamUnavailable)."""
    assert _catalog is not None
    _catalog.set_error(error)


def set_catalog_list_error(error: Exception | None) -> None:
    """Script a failure of the active-specification guard collection read only."""
    assert _catalog is not None
    _catalog.set_list_error(error)


def catalog_calls() -> list[str]:
    """The product-spec ids the rule logic asked the catalog port for."""
    assert _catalog is not None
    return _catalog.calls


def catalog_list_calls() -> list[dict[str, Any]]:
    """The active-specification guard reads the registry handlers issued."""
    assert _catalog is not None
    return _catalog.list_calls


def audit_rows() -> list[dict[str, Any]]:
    """Audit rows written by the handlers (parsed INSERT columns)."""
    provider = deps.get_provider()
    assert provider is not None
    db = provider.db  # type: ignore[attr-defined]
    assert isinstance(db, _HarnessDB)
    return db.audit_rows


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def executed_sql() -> list[str]:
    """Every SQL statement the repository issued against the stub DB."""
    # The stub DB is reachable through the provider seam.
    provider = deps.get_provider()
    assert provider is not None
    db = provider.db  # type: ignore[attr-defined]
    assert isinstance(db, _fakedb.ScriptedDB)
    return db.sql()


def reference_dsql() -> Any:
    """The reference-data fake behind the stub DB (entry + outbox rows).

    The outbox rows of ``ReferenceDataStateChangeEvent`` are asserted here
    (exactly one per accepted create/retirement, zero on every rejection);
    the published envelopes are asserted via :func:`published_envelopes`.
    """
    provider = deps.get_provider()
    assert provider is not None
    db = provider.db  # type: ignore[attr-defined]
    assert isinstance(db, _HarnessDB)
    return db.reference


def _inject_caller() -> None:
    """Replace JWT verification with a fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in py-common's unit suites.
    """
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> Caller:
        raw = event.get("headers") if isinstance(event, dict) else None
        lowered = (
            {str(k).lower(): str(v) for k, v in raw.items()}
            if isinstance(raw, dict)
            else {}
        )
        authorization = lowered.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "service-catalog.yaml"
_SPEC_BODY = _SPEC_PATH.read_bytes()


def _proxy_event(environ: WSGIEnvironment) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy event from the WSGI environment."""
    headers = {
        key[len("HTTP_") :].replace("_", "-").lower(): value
        for key, value in environ.items()
        if key.startswith("HTTP_")
    }
    if "CONTENT_TYPE" in environ:
        headers["content-type"] = environ["CONTENT_TYPE"]
    body = environ.get("wsgi.input")
    body_str: str | None = None
    is_base64 = False
    if body is not None:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > 0:
            raw = body.read(length)
            try:
                body_str = raw.decode("utf-8")
            except UnicodeDecodeError:
                # Mirror API Gateway HTTP API: a request body that is not valid
                # UTF-8 is delivered base64-encoded with isBase64Encoded=true.
                body_str = base64.b64encode(raw).decode("ascii")
                is_base64 = True
    event: dict[str, Any] = {
        "requestContext": {
            "http": {
                "method": environ.get("REQUEST_METHOD", "GET"),
                "path": environ.get("PATH_INFO", "/"),
            }
        },
        "headers": headers,
        "rawQueryString": environ.get("QUERY_STRING", ""),
        "body": body_str,
    }
    if is_base64:
        event["isBase64Encoded"] = True
    return event


def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
    """WSGI entrypoint: invoke the Lambda router and return its proxy result.

    Also serves the contract document itself at ``/openapi.json`` so
    Schemathesis can load the spec through this app.
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    try:
        status_line = f"{status_code} {http.HTTPStatus(status_code).phrase}"
    except ValueError:
        status_line = f"{status_code} Status"
    headers = [
        (str(key), str(value)) for key, value in (result.get("headers") or {}).items()
    ]
    start_response(status_line, headers)
    body = result.get("body") or ""
    return [body.encode("utf-8")]


# --------------------------------------------------------------------------
# Direct-call helper for the explicit (non-Schemathesis) shape tests
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CallResult:
    """The outcome of one harness call: status, headers and parsed body."""

    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON (dict/list) or None when the body is empty

    @property
    def json(self) -> Any:
        return self.body


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/serviceSpecification?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": None}`` to
    exercise the 401 path.
    """
    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if raw_body is not None:
        payload = raw_body.encode("utf-8")
    elif json_body is not None:
        payload = json.dumps(json_body).encode("utf-8")
    else:
        payload = b""

    environ: WSGIEnvironment = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(payload),
    }
    all_headers: dict[str, str | None] = {"Authorization": "Bearer contract-token"}
    if headers:
        all_headers.update(headers)
    for key, value in all_headers.items():
        if value is None:
            continue
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    if payload:
        environ["CONTENT_TYPE"] = content_type
        environ["CONTENT_LENGTH"] = str(len(payload))

    captured: dict[str, Any] = {}

    def start_response(
        status_line: str, response_headers: Iterable[tuple[str, str]]
    ) -> None:
        captured["status_line"] = status_line
        captured["headers"] = list(response_headers)

    chunks = list(app(environ, start_response))
    body_bytes = b"".join(chunks)
    status = int(captured["status_line"].split(" ", 1)[0])
    response_headers = {str(k).lower(): str(v) for k, v in captured.get("headers", [])}
    parsed: Any = None
    if body_bytes:
        parsed = json.loads(body_bytes.decode("utf-8"))
    return CallResult(status=status, headers=response_headers, body=parsed)
