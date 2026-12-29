"""WSGI adapter that serves the orchestration Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``orchestration.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/orchestration.yaml`` without AWS or a
running server (the ``service_ordering_wsgi.py`` pattern).

The harness runs a *healthy orchestration* configuration by default:

- a verified **orderOperations** caller is injected in place of JWT
  verification (the JWT wiring itself is proven in
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py``). The
  fake still answers a **missing** bearer token with the TMF 401
  ``MissingToken`` (the deployed behaviour), so the contract's 401 path is
  exercised for the missing-token case; tampered/expired/wrong-audience
  tokens are unreachable here by design (the token content is not verified)
  — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (a customer-PM for the
  read/command deny legs; the orchestration M2M client is deliberately NOT
  granted the TMF701 API — design D14);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests;
- DSQL is the service's in-memory fake
  (``services/orchestration/tests/fakedb.py``, loaded under a unique
  module name so it cannot collide with the other harnesses' ``fakedb``);
- the hub publisher is a fake that collects envelopes (the event-leg
  assertions are made from the collected envelopes and the outbox rows);
- the upstream (service-ordering) and catalog (service-catalog) clients are
  **scriptable** fakes: the upstream client serves a registered service
  order (the contract's running example) with a raises mode for the 503
  leg; the catalog client resolves the spec to the published three-step
  pattern (one PONR-flagged, one named milestone — the design › Test design
  hooks seed shape);
- the Lambda client (control callbacks + re-invoke), the dedupe client, the
  product-ordering client and the hub client are fakes that record their
  calls (the router surface never reaches them in a healthy configuration);
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  and both clients are faked, so the M2M token path is not exercised here;
  it is covered by ``services/orchestration/tests/test_clients.py`` and
  ``tests/security/test_orchestration_security.py``);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's module-scoped fixture (its own table name, isolated from the
  other harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at
  import (a shared global other modules read — the CPQ-harness rule); each
  test module sets/restores it around its own runs.

The default inventory (recreated by :func:`reset_harness`) is the design ›
Test design hooks seed: one plan for ``so-1`` with three items wired in
dependency order (one PONR-flagged, one named milestone), one open fallout
task and one order-status roll-up — so every read answers a contract-valid
200 and the commands have a live plan to act on.
"""

from __future__ import annotations

import base64
import contextlib
import http
import importlib.util
import io
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only fakedb is
# loaded below under a UNIQUE module name — several services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process.
sys.path.insert(0, str(ROOT / "services" / "orchestration" / "src"))

# Environment the handlers read at import — set BEFORE importing orchestration.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault(
    "GALAXY_PLAN_ITEM_FUNCTION_ARN",
    "arn:aws:lambda:us-east-2:123456789012:function:"
    "galaxy-dev-orchestration-plan-item:live",
)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-orchestration-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-orchestration-contract")
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "orchestration" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "orchestration_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

_INSERT_PLAN_RE = re.compile(
    r"INSERT INTO orchestration_plan\s*\((?P<cols>[^)]*)\)",
    re.IGNORECASE,
)


class _HarnessDSQL:
    """The service's in-memory fake + the deployed schema's UNIQUE
    constraints.

    The deployed ``orchestration_plan`` carries ``UNIQUE (service_order_id)``
    (m-1119) — the one-plan-per-service-order backstop. The service's
    in-memory fake does **not** enforce it (its unit tests force the
    violation via a test hook). The harness enforces it so the contract suite
    sees the deployed behaviour: a duplicate plan insert raises
    ``psycopg.errors.UniqueViolation`` and the plan builder rolls back and
    resolves to the original plan (spec scenario "Synchronous trigger returns
    the original result" / "Duplicate creation event creates no duplicate
    plan").
    """

    def __new__(cls) -> Any:
        import psycopg

        class _Constrained(_fakedb.FakeDSQL):
            def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
                match = _INSERT_PLAN_RE.search(sql)
                if match:
                    cols = [c.strip() for c in match.group("cols").split(",")]
                    if "service_order_id" in cols:
                        idx = cols.index("service_order_id")
                        value = (
                            params[idx]
                            if params is not None and idx < len(params)
                            else None
                        )
                        existing = self.tables.get("orchestration_plan", [])
                        if any(
                            str(row.get("service_order_id")) == str(value)
                            for row in existing
                        ):
                            raise psycopg.errors.UniqueViolation(
                                "duplicate key value violates unique constraint "
                                '"orchestration_plan_service_order_id_key"'
                            )
                return super().execute(sql, params)

        return _Constrained()


from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import deps, router

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-orch-contract"

#: The verified order-operations caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: A user holding only the customer-project-manager role — denied BOTH
#: ``orchestrationCommand`` and ``viewOrchestrationData`` (m-1129 /
#: TM-ORCH-01: reads are NOT token-only).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: An admin user (rides the delivered ``adminFullAccess`` blanket).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: The dedicated orchestration M2M client — it publishes events and submits
#: fulfillment reports; it never calls the TMF701 API (design D14), so the
#: deployed Cedar grants do not cover it here.
M2M_CALLER = Caller(kind="client", subject="client-orchestration-m2m", roles=())

# ---------------------------------------------------------------------------
# The seed constants (the same ids the service's own test suite uses — the
# contract's running example).
# ---------------------------------------------------------------------------

PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000001"
ITEM_ID = "9a8b7c6d-0000-4000-8000-00000000000a"
ITEM_B_ID = "9a8b7c6d-0000-4000-8000-00000000000b"
ITEM_C_ID = "9a8b7c6d-0000-4000-8000-00000000000c"
TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
#: The manual-task id the contract's examples use (add-capability-registry).
MANUAL_TASK_ID = "7d8e9f10-0000-4000-8000-000000000007"
SERVICE_ORDER_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PRODUCT_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
SERVICE_ORDER_ITEM_ID = "soi-1"
SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000001"
PATTERN_ID = "7f1c2d3e-0000-4000-8000-000000000001"


def default_steps() -> list[dict[str, Any]]:
    """Three dependent steps (one PONR-flagged, one named milestone) — the
    design › Test design hooks seed shape."""
    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    return [
        {
            "id": "design-connectivity",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "activate-security",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": ["design-connectivity"],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": True,
        },
        {
            "id": "start-billing",
            "kind": "callSystem",
            "system": "nrm",
            "operation": "startCharging",
            "completionMode": "sync",
            "dependsOn": ["activate-security"],
            "retryPolicy": retry,
            "timeout": "P3D",
            "ponr": False,
        },
    ]


def resolved_pattern(
    *,
    pattern_id: str = PATTERN_ID,
    version: int = 1,
    steps: list[dict[str, Any]] | None = None,
    lifecycle_status: str = "published",
) -> Any:
    """The ``ResolvedPattern`` the fake catalog client returns."""
    from orchestration.catalog_client import ResolvedPattern

    document = {
        "dslVersion": "1.0",
        "steps": steps if steps is not None else default_steps(),
    }
    return ResolvedPattern(
        pattern_id=pattern_id,
        version=version,
        document=document,
        lifecycle_status=lifecycle_status,
    )


def service_order(
    *,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    items: list[dict[str, Any]] | None = None,
    requested_completion_date: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A service-ordering ``ServiceOrder`` read shape (the fields the plan
    builder consumes)."""
    order: dict[str, Any] = {
        "id": service_order_id,
        "href": (
            f"/tmf-api/serviceOrderingManagement/v5/serviceOrder/{service_order_id}"
        ),
        "@type": "ServiceOrder",
        "state": "acknowledged",
        "relatedEntity": [
            {
                "role": "productOrder",
                "@type": "ProductOrderRef",
                "id": product_order_id,
            }
        ],
        "serviceOrderItem": items if items is not None else [service_order_item()],
    }
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    order.update(extra)
    return order


def service_order_item(
    *,
    item_id: str = SERVICE_ORDER_ITEM_ID,
    spec_id: str = SPEC_ID,
    sites: list[str] | None = None,
    characteristics: dict[str, Any] | None = None,
    product_order_item_id: str | None = None,
) -> dict[str, Any]:
    """One ``serviceOrderItem`` (the shape service-ordering serves).

    ``product_order_item_id`` links the item to its product order item so the
    plan builder can derive the ``productSpecificationId`` resolution context
    attribute (design §5.1)."""
    service: dict[str, Any] = {
        "@type": "Service",
        "serviceSpecification": {"id": spec_id, "@type": "ServiceSpecificationRef"},
    }
    if sites is not None:
        service["place"] = [
            {"id": site, "@type": "GeographicSiteRef"} for site in sites
        ]
    if characteristics:
        service["serviceCharacteristic"] = [
            {"name": name, "value": value} for name, value in characteristics.items()
        ]
    item: dict[str, Any] = {
        "id": item_id,
        "action": "add",
        "state": "acknowledged",
        "service": service,
    }
    if product_order_item_id is not None:
        item["productOrderItemId"] = product_order_item_id
    return item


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


class _FakeUpstreamClient:
    """Scripted service-order reads (the event is a trigger, not a data
    source — ADR-0015) + a recorded fulfillment-report path."""

    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}
        self.raises: Exception | None = None
        self.calls: list[str] = []
        self.reports: list[tuple[str, str, Any, str]] = []

    def get_service_order(self, service_order_id: str) -> dict[str, Any]:
        self.calls.append(service_order_id)
        if self.raises is not None:
            raise self.raises
        order = self.orders.get(service_order_id)
        if order is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"service order '{service_order_id}' does not exist",
            )
        return order

    def report_fulfillment_status(
        self,
        order_id: str,
        *,
        signal: str,
        items: list[dict[str, Any]] | None = None,
        idempotency_key: str,
    ) -> None:
        self.reports.append((order_id, signal, items, idempotency_key))


class _FakeCatalogClient:
    """Scripted pattern resolution: spec id → ResolvedPattern (the default:
    the published three-step pattern for the running example's spec)."""

    def __init__(self) -> None:
        self.patterns: dict[str, Any] = {}
        self.spec_refs: dict[str, str | None] = {}
        self.raises: Exception | None = None
        self.spec_calls: list[str] = []
        self.pattern_calls: list[str] = []

    def resolve_published_pattern(self, spec_id: str) -> Any:
        self.spec_calls.append(spec_id)
        if self.raises is not None:
            raise self.raises
        pattern_id = self.spec_refs.get(spec_id)
        if pattern_id is None:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                message=f"service specification '{spec_id}' has no attached "
                "fulfillment pattern",
            )
        pattern = self.patterns.get(pattern_id)
        if pattern is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"fulfillment pattern '{pattern_id}' does not exist",
            )
        self.pattern_calls.append(pattern_id)
        return pattern

    def get_pattern(self, pattern_id: str) -> dict[str, Any]:
        pattern = self.patterns.get(pattern_id)
        if pattern is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"fulfillment pattern '{pattern_id}' does not exist",
            )
        document = getattr(pattern, "document", {}) or {}
        return {
            "version": getattr(pattern, "version", 1),
            "lifecycleStatus": getattr(pattern, "lifecycle_status", "published"),
            "dslVersion": document.get("dslVersion", "1.0"),
            "steps": document.get("steps", []),
        }


class _FakeLambdaClient:
    """Records control callbacks and re-invoke calls (the router surface
    reaches them only through the fallout-action retry leg)."""

    def __init__(self) -> None:
        self.callbacks: list[dict[str, Any]] = []
        self.invokes: list[dict[str, Any]] = []
        self.raises: Exception | None = None

    def send_durable_execution_callback_success(
        self, *, CallbackId: str, Result: bytes
    ) -> dict[str, Any]:
        if self.raises is not None:
            raise self.raises
        self.callbacks.append({"CallbackId": CallbackId, "Result": Result})
        return {}

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        if self.raises is not None:
            raise self.raises
        self.invokes.append(kwargs)
        return {"StatusCode": 202}


class _FakeDedupeTable:
    """The raw-value DynamoDB table surface the conditional-claim pattern
    uses (the router surface never reaches it; the coordinator does)."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        key = str(Item["consumer_event_id"])
        if "attribute_not_exists" in ConditionExpression and key in self.items:
            response = {"Error": {"Code": "ConditionalCheckFailedException"}}
            raise ClientError(response, "PutItem")
        self.items[key] = Item

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.items.pop(str(Key["consumer_event_id"]), None)


class _FakeDedupeClient:
    """The DynamoDB **resource** stand-in (``.Table(name)`` → table)."""

    def __init__(self, table: _FakeDedupeTable | None = None) -> None:
        self._table = table or _FakeDedupeTable()

    def Table(self, name: str) -> _FakeDedupeTable:
        return self._table


class _FakeProductOrderingClient:
    """Scripted product-order reads (the router surface never reaches them
    in a healthy configuration)."""

    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}
        self.calls: list[str] = []
        self.reports: list[tuple[str, str, Any, str]] = []

    def get_product_order(self, product_order_id: str) -> dict[str, Any]:
        self.calls.append(product_order_id)
        order = self.orders.get(product_order_id)
        if order is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{product_order_id}' does not exist",
            )
        return order

    def report_fulfillment_status(
        self,
        order_id: str,
        *,
        signal: str,
        items: list[dict[str, Any]] | None = None,
        idempotency_key: str,
    ) -> None:
        self.reports.append((order_id, signal, items, idempotency_key))


class _FakeHubClient:
    """The integration-hub seam: capability resolution (the plan builder and
    the amendment-add path call it) plus the delivered invoke/poll seam (the
    router surface never reaches invoke/poll; the durable plan-item execution
    does). Capability resolution is scriptable per capability
    (``resolution_outcomes``) and records every call (``resolutions``) so the
    one-resolution-per-distinct-context contract can be asserted."""

    def __init__(self) -> None:
        self.invokes: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.resolutions: list[dict[str, Any]] = []
        #: capability name → ``ResolutionOutcome`` (default: manual fallback).
        self.resolution_outcomes: dict[str, Any] = {}
        #: Optional context-aware script: called as
        #: ``fn(capability=..., context=..., instant=...)`` before the map.
        self.resolution_fn: Any = None
        #: ``scripted_error`` may also be a dict ``{capability: exc}``.
        self.raise_on_resolve: dict[str, Exception] | None = None
        self._invoke_results: list[Any] = []
        self._poll_results: list[Any] = []

    def resolve_capability(
        self, *, capability: str, context: dict[str, str], instant: str
    ) -> Any:
        from orchestration.hub_client import ResolutionOutcome

        self.resolutions.append(
            {"capability": capability, "context": dict(context), "instant": instant}
        )
        if self.raise_on_resolve is not None:
            exc = self.raise_on_resolve.get(capability)
            if exc is not None:
                raise exc
            if "*" in self.raise_on_resolve:
                raise self.raise_on_resolve["*"]
        if self.resolution_fn is not None:
            return self.resolution_fn(
                capability=capability, context=context, instant=instant
            )
        outcome = self.resolution_outcomes.get(capability)
        if outcome is None:
            outcome = ResolutionOutcome(
                capability=capability,
                instant=instant,
                resolved_at=instant,
                adapter_kind="manual",
            )
        return outcome

    def queue_invoke(self, result: Any) -> None:
        self._invoke_results.append(result)

    def queue_poll(self, result: Any) -> None:
        self._poll_results.append(result)

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
        callback_id: str | None = None,
    ) -> Any:
        from orchestration.hub_client import HubInvokeResult

        self.invokes.append(
            {
                "systemId": system_id,
                "operation": operation,
                "payload": payload,
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
                "callbackId": callback_id,
            }
        )
        if self._invoke_results:
            return self._invoke_results.pop(0)
        return HubInvokeResult(
            status="accepted", external_ref="ext-1", data=None, error=None
        )

    def poll(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> Any:
        from orchestration.hub_client import HubPollResult

        self.polls.append(
            {
                "systemId": system_id,
                "operation": operation,
                "externalRef": external_ref,
                "correlationId": correlation_id,
            }
        )
        if self._poll_results:
            return self._poll_results.pop(0)
        return HubPollResult(status="pending", data=None, error=None)


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher and
    both clients are faked, so the M2M token path is not exercised here)."""


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_upstream: _FakeUpstreamClient | None = None
_catalog: _FakeCatalogClient | None = None
_lambda: _FakeLambdaClient | None = None
_dedupe: _FakeDedupeTable | None = None
_product_ordering: _FakeProductOrderingClient | None = None
_hub: _FakeHubClient | None = None
_caller: Caller = ORDER_OPERATIONS_CALLER


def _install_fakes(seed_inventory: bool = True) -> None:
    """Wire the in-memory DSQL, policy client, publisher, upstream/catalog/
    lambda/dedupe/product-ordering/hub clients and secrets into the seams."""
    global _conn, _policy, _publisher, _upstream, _catalog, _lambda
    global _dedupe, _product_ordering, _hub, _caller
    _conn = _HarnessDSQL()
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _upstream = _FakeUpstreamClient()
    _catalog = _FakeCatalogClient()
    _lambda = _FakeLambdaClient()
    _dedupe = _FakeDedupeTable()
    _product_ordering = _FakeProductOrderingClient()
    _hub = _FakeHubClient()
    _caller = ORDER_OPERATIONS_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_upstream_client(_upstream)
    deps.set_catalog_client(_catalog)
    deps.set_lambda_client(_lambda)
    deps.set_dedupe_client(_FakeDedupeClient(_dedupe))
    deps.set_product_ordering_client(_product_ordering)
    deps.set_hub_client(_hub)
    deps.set_secrets(_FakeSecrets())
    if seed_inventory:
        seed_default_inventory()


def seed_default_inventory() -> None:
    """The design › Test design hooks seed: the running example's service
    order + published pattern in the client fakes, and the plan/items/fallout
    task/order-status rows the read surface serves.

    The three plan items all reference the same service order item, so each
    carries that item's build-time input fingerprint (the amendment diff
    compares the current order's fingerprint against it — an unchanged order
    diffs to no changes, so the amendment command applies rather than
    rejecting)."""
    from orchestration import plan_builder

    assert _upstream is not None and _catalog is not None and _conn is not None
    soi = service_order_item(sites=["site-a"])
    fingerprint = plan_builder.input_fingerprint(soi)
    _upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[soi],
        requested_completion_date="2026-12-31T00:00:00+00:00",
    )
    _catalog.patterns[PATTERN_ID] = resolved_pattern()
    _catalog.spec_refs[SPEC_ID] = PATTERN_ID
    _conn.seed(
        "orchestration_plan",
        [
            {
                "id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "state": "active",
                "generation": 1,
                "jeopardy": False,
                "hold_reason": None,
                "cancellation_ref": None,
                "last_applied_revision_ref": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )
    _conn.seed(
        "orchestration_plan_item",
        [
            {
                "id": ITEM_ID,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": SERVICE_ORDER_ITEM_ID,
                "pattern_id": PATTERN_ID,
                "pattern_version": 1,
                "step_id": "design-connectivity",
                "step_name": None,
                "site_id": "site-a",
                "input_fingerprint": fingerprint,
                "depends_on": [],
                "state": "completed",
                "ponr": False,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": 1,
                "started_attempt": 1,
                "execution_arn": None,
                "execution_name": f"{ITEM_ID}-g1-a1",
                "callback_id": None,
                "external_refs": {"externalRef": "ext-1"},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": "2026-12-31T00:00:00+00:00",
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T09:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T09:00:00+00:00",
            },
            {
                "id": ITEM_B_ID,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": SERVICE_ORDER_ITEM_ID,
                "pattern_id": PATTERN_ID,
                "pattern_version": 1,
                "step_id": "activate-security",
                "step_name": "Service live",
                "site_id": "site-a",
                "input_fingerprint": fingerprint,
                "depends_on": [ITEM_ID],
                "state": "waiting",
                "ponr": True,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": 1,
                "started_attempt": 1,
                "execution_arn": None,
                "execution_name": f"{ITEM_B_ID}-g1-a1",
                "callback_id": "cb-1",
                "external_refs": {},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": "2026-12-31T00:00:00+00:00",
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T09:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T09:00:00+00:00",
            },
            {
                "id": ITEM_C_ID,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": SERVICE_ORDER_ITEM_ID,
                "pattern_id": PATTERN_ID,
                "pattern_version": 1,
                "step_id": "start-billing",
                "step_name": None,
                "site_id": "site-a",
                "input_fingerprint": fingerprint,
                "depends_on": [ITEM_B_ID],
                "state": "pending",
                "ponr": False,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": None,
                "started_attempt": None,
                "execution_arn": None,
                "execution_name": None,
                "callback_id": None,
                "external_refs": {},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": "2026-12-31T00:00:00+00:00",
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            },
        ],
    )
    _conn.seed(
        "orchestration_order_status",
        [
            {
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "plan_id": PLAN_ID,
                "state": "active",
                "jeopardy": False,
                "items_total": 3,
                "items_completed": 1,
                "items_running": 1,
                "items_pending": 1,
                "items_failed": 0,
                "last_signal": "firstActivity",
                "last_reported_at": None,
                "updated_at": "2026-12-11T09:00:00+00:00",
            }
        ],
    )


def seed_fallout_state(
    conn: Any,
    *,
    item_id: str = ITEM_C_ID,
    task_id: str = TASK_ID,
    step_id: str = "start-billing",
    failure_reason: str = "polling exhausted",
    failure_code: str | None = "poll-timeout",
    attempts: int = 3,
    callback_id: str | None = "cb-3",
) -> None:
    """Put ``item_id`` into ``fallout`` and open a fallout task for it — the
    consistent state the operator-action legs need (the action requires the
    task ``open`` AND the item ``fallout``)."""
    rows = conn.tables.get("orchestration_plan_item", [])
    for row in rows:
        if row["id"] == item_id:
            row["state"] = "fallout"
            row["step_id"] = step_id
            row["last_error"] = failure_reason
            row["callback_id"] = callback_id
    conn.seed(
        "orchestration_fallout_task",
        [
            {
                "id": task_id,
                "plan_id": PLAN_ID,
                "item_id": item_id,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "state": "open",
                "failure_reason": failure_reason,
                "failure_code": failure_code,
                "attempts": attempts,
                "payload": {},
                "last_action": None,
                "action_comment": None,
                "resolved_at": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh DSQL, policy, publisher, clients)
    and re-seed the default inventory so every contract test starts from a
    clean, healthy configuration.

    Per-operation isolation: without this, one operation's writes (created
    plans, outbox rows, idempotency records) leak into the next operation's
    generated cases and the suite's result depends on the run order.
    """
    _install_fakes(seed_inventory=True)


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the request answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_upstream(raises: Exception | None = None) -> None:
    """Script the upstream fake (the 503 ``DependencyUnavailable`` leg).

    ``raises=<exception>`` → every service-order read raises it.
    ``reset_harness()`` restores the default (registered running example).
    """
    assert _upstream is not None
    _upstream.raises = raises


def set_catalog(raises: Exception | None = None) -> None:
    """Script the catalog fake (the 503 leg). ``raises=<exception>`` → every
    pattern resolution raises it. ``reset_harness()`` restores the default.

    The plan-build pre-check returns an existing plan before any catalog read
    (add-capability-registry, design §5.2 / task 3.3), so a scripted catalog
    failure only reaches the catalog on a fresh plan build: when ``raises`` is
    set, the default seeded plan and items are cleared so the trigger builds
    (and the catalog is consulted)."""
    assert _catalog is not None
    _catalog.raises = raises
    if raises is not None and _conn is not None:
        _conn.tables["orchestration_plan"] = []
        _conn.tables["orchestration_plan_item"] = []


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the deny legs)."""
    global _caller
    _caller = caller


def upstream() -> _FakeUpstreamClient:
    """The current fake upstream client (register orders on it)."""
    assert _upstream is not None
    return _upstream


def catalog() -> _FakeCatalogClient:
    """The current fake catalog client (script patterns on it)."""
    assert _catalog is not None
    return _catalog


def lambda_client() -> _FakeLambdaClient:
    """The current fake Lambda client (control-callback assertions)."""
    assert _lambda is not None
    return _lambda


def hub() -> _FakeHubClient:
    """The current fake integration-hub client (script resolution outcomes on
    it and read the recorded resolution/invoke calls)."""
    assert _hub is not None
    return _hub


def product_ordering() -> _FakeProductOrderingClient:
    """The current fake product-ordering client (seed product orders on it)."""
    assert _product_ordering is not None
    return _product_ordering


def seed_product_order(
    *,
    product_order_id: str = PRODUCT_ORDER_ID,
    item_id: str = "poi-1",
    product_specification_id: str = "ps-1",
    **extra: Any,
) -> dict[str, Any]:
    """Seed a product order the plan builder reads for the
    ``productSpecificationId`` resolution context attribute (design §5.1)."""
    assert _product_ordering is not None
    order: dict[str, Any] = {
        "id": product_order_id,
        "@type": "ProductOrder",
        "productOrderItem": [
            {
                "id": item_id,
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": product_specification_id,
                        "@type": "ProductSpecificationRef",
                    },
                },
            }
        ],
    }
    order.update(extra)
    _product_ordering.orders[product_order_id] = order
    return order


def seed_manual_task(
    conn: Any,
    *,
    task_id: str = MANUAL_TASK_ID,
    plan_item_id: str = ITEM_B_ID,
    plan_id: str = PLAN_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    service_order_item_id: str = SERVICE_ORDER_ITEM_ID,
    site_id: str | None = "site-a",
    capability: str = "provisionDevice",
    state: str = "open",
    characteristics: list[dict[str, Any]] | None = None,
    created_at: str = "2026-12-20T09:00:00+00:00",
    updated_at: str = "2026-12-20T09:00:00+00:00",
    completed_at: str | None = None,
    completed_by: str | None = None,
    stamp_item: bool = True,
) -> dict[str, Any]:
    """Seed a ``manualTask`` row and (optionally) point its plan item at it,
    stamping the pinned manual routing columns (add-capability-registry
    design §6/§8)."""
    row: dict[str, Any] = {
        "id": task_id,
        "plan_item_id": plan_item_id,
        "plan_id": plan_id,
        "product_order_id": product_order_id,
        "service_order_id": service_order_id,
        "service_order_item_id": service_order_item_id,
        "site_id": site_id,
        "capability": capability,
        "state": state,
        "characteristics": characteristics if characteristics is not None else [],
        "completed_at": completed_at,
        "completed_by": completed_by,
        "created_at": created_at,
        "updated_at": updated_at,
    }
    conn.seed("orchestration_manual_task", [row])
    if stamp_item:
        for item in conn.tables.get("orchestration_plan_item", []):
            if item["id"] == plan_item_id:
                item["state"] = "waiting"
                item["capability_name"] = capability
                item["adapter_kind"] = "manual"
                item["adapter_id"] = None
                item["routing_rule_id"] = None
                item["resolved_system_id"] = None
                item["resolved_operation"] = None
                item["resolved_completion_mode"] = None
                item["resolved_at"] = created_at
                item["manual_task_id"] = task_id
                item["callback_id"] = item.get("callback_id") or "cb-1"
    return row


def dedupe() -> _FakeDedupeTable:
    """The current fake dedupe table (the coordinator's claim assertions)."""
    assert _dedupe is not None
    return _dedupe


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def dsql() -> Any:
    """The current in-memory DSQL connection (row assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the orchestration table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the orchestration suite must not leak its table
    name into the other modules' runs (the CPQ-harness rule).
    """
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = IDEMPOTENCY_TABLE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the orchestration caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so an orchestration test can run while another component's fake is
    active, and the injected principal would be wrong. This context manager
    re-applies the orchestration injection for the wrapped block and restores
    the previous ``authenticate`` afterwards, so the suite neither depends on
    import order nor leaks its fake into the other modules' runs (the m-0200
    lesson; the CPQ-harness ``admin_caller()`` pattern).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


#: A JWT-shaped bearer token the harness accepts (three non-empty
#: ``.``-separated segments). The explicit shape tests send this through
#: ``call``; the token's signature is not verified (the harness injects the
#: configured caller).
TEST_TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJvcHMtY29udHJhY3Qtc3ViIn0.signature"


def _looks_like_jwt(token: str) -> bool:
    """True when the token has a JWT's shape (header.payload.signature)."""
    parts = token.split(".")
    return len(parts) == 3 and all(part for part in parts)


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after
    parsing; the fake stages the caller in the verified-caller contextvar
    exactly like the real one (the wiring is proven in py-common's
    test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). It also mirrors the deployed **shape gate**: a
    bearer that is not a JWT (three non-empty ``.``-separated segments) is
    rejected 401 ``InvalidToken`` — Schemathesis's generated *garbage* bearer
    tokens stay on the deployed 401 path instead of reaching the business
    logic (the same gate the integration-hub harness applies). The token's
    *content* is not verified here — signature/expiry/audience validation is
    proven in py-common's unit suites.
    """
    from galaxy_common.tmf import TmfApiError as _TmfApiError
    from galaxy_common.tmf import TmfErrorKind as _TmfErrorKind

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
            raise _TmfApiError(_TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        if not _looks_like_jwt(token.strip()):
            raise _TmfApiError(_TmfErrorKind.AUTHENTICATION, reason="InvalidToken")
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "orchestration.yaml"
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
                # The handler's parse_request decodes it and answers a TMF 400
                # for a body that is not valid JSON — a malformed body is a
                # client error, never a 500 (a strict .decode("utf-8") here
                # would raise UnicodeDecodeError and surface as ST101).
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
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/processFlow?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": None}`` to
    send no bearer and exercise the 401 path.
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if raw_body is not None:
        payload = raw_body.encode("utf-8")
    elif json_body is not None:
        payload = _json.dumps(json_body).encode("utf-8")
    else:
        payload = b""

    environ: WSGIEnvironment = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(payload),
    }
    all_headers: dict[str, str | None] = {"Authorization": f"Bearer {TEST_TOKEN}"}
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
        parsed = _json.loads(body_bytes.decode("utf-8"))
    return CallResult(status=status, headers=response_headers, body=parsed)
