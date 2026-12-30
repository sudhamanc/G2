"""WSGI adapter that serves the service-ordering Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``service_ordering.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/service-ordering.yaml`` without AWS or a
running server (the ``product_ordering_wsgi.py`` pattern).

The harness runs a *healthy service-ordering* configuration by default:

- a verified **orderOperations** caller is injected in place of JWT
  verification (the JWT wiring itself is proven in
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py``). The
  fake still answers a **missing** bearer token with the TMF 401
  ``MissingToken`` (the deployed behaviour), so the contract's 401 path is
  exercised for the missing-token case; tampered/expired/wrong-audience
  tokens are unreachable here by design (the token content is not verified)
  — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (the service-ordering
  M2M client for the machine-caller leg; a customer-PM for the read leg);
- the policy client is a **scriptable** fake (``set_policy``): with no
  scripted ``decision``/``raises`` it evaluates the order-read permits for the
  injected caller (scope-order-reads-to-assigned-customers task 8.1: Client,
  unrestricted roles and users holding neither scoped role → ALLOW; a
  customer-scoped ``customerProjectManager``/``programManager`` → ALLOW on the
  collection resource, and on ``ServiceOrder``/``ServiceOrderDecomposition``
  only when the context's ``assignedCustomers`` intersects the non-empty
  ``targetCustomers`` set, else ``IMPLICIT_DENY``; other actions default
  ALLOW so the command shapes stay healthy). Scripting ``decision`` (→ 403) or
  ``raises`` (→ 503 fail closed) overrides that evaluation, optionally on a
  single 1-based policy call via ``on_call`` (gate-only / item-only failure);
- DSQL is the service's in-memory fake
  (``services/service-ordering/tests/fakedb.py``, loaded under a unique
  module name so it cannot collide with the other harnesses' ``fakedb``);
- the hub publisher is a fake that collects envelopes (the event-leg
  assertions are made from the collected envelopes and the outbox rows);
- the product-order and service-catalog clients are **scriptable** fakes:
  the product-order client serves registered orders (the contract's running
  example) with a raises mode for the 503 ``DependencyUnavailable`` leg; the
  service-catalog client serves a default MATCHED evaluation (one fulfillable
  per-site target) plus a non-fulfillable specification, with a raises mode
  for the 503 leg (design §4);
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  and both clients are faked, so the M2M token path is not exercised here; it
  is covered by ``services/service-ordering/tests/test_m2m.py`` and
  ``tests/security/test_service_ordering_security.py``);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's module-scoped fixture (its own table name, isolated from the
  other harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at
  import (a shared global other modules read — the CPQ-harness rule); each
  test module sets/restores it around its own runs.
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
sys.path.insert(0, str(ROOT / "services" / "service-ordering" / "src"))

# Environment the handlers read at import — set BEFORE importing
# service_ordering.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault(
    "GALAXY_AUTH_AUDIENCE", "client-web,client-service-ordering-m2m"
)
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-service-ordering-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-service-ordering-contract"
)
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "service-ordering" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "service_ordering_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_ordering import deps, router

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-so-contract"

#: The verified order-operations caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: The dedicated service-ordering M2M client (the command machine caller —
#: scenario "Authorized machine caller is accepted").
M2M_CALLER = Caller(kind="client", subject="client-service-ordering-m2m", roles=())

#: A user holding only the customer-project-manager role (denied commands; the
#: order-read evaluator scopes this caller to its assigned customers).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

# ---------------------------------------------------------------------------
# The catalog constants (the same ids the service's own test suite uses —
# the contract's running example).
# ---------------------------------------------------------------------------

#: A valid fulfillable service specification every fake test can reference.
FULFILLABLE_SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000001"
#: A specification with no published fulfillment pattern (NOT_FULFILLABLE).
NON_FULFILLABLE_SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000009"
#: A product specification version with an active decomposition rule.
ACTIVE_PSV_ID = "6b1c2d3e-0000-4000-8000-000000000001"
#: A product specification version with no active rule.
RULELESS_PSV_ID = "6b1c2d3e-0000-4000-8000-000000000003"
#: The rule version the fake evaluation stamps.
RULE_VERSION_ID = "8c1c2d3e-0000-4000-8000-000000000001"


def evaluation_result(
    outcome: str = "MATCHED",
    *,
    results: list[dict[str, Any]] | None = None,
    psv_id: str = ACTIVE_PSV_ID,
) -> dict[str, Any]:
    """A service-catalog ``DecompositionEvaluationResult`` shape."""
    result: dict[str, Any] = {
        "productSpecificationVersionId": psv_id,
        "outcome": outcome,
        "results": results if results is not None else [],
    }
    if outcome == "MATCHED":
        result["ruleVersionId"] = RULE_VERSION_ID
        result["ruleVersionNumber"] = 1
    return result


def matched_results(
    spec_id: str = FULFILLABLE_SPEC_ID,
    *,
    role: str = "CFS",
    multiplicity: str = "perSite",
    sites: list[str] | None = None,
    characteristics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The standard MATCHED results: one per site (or one per-item)."""
    chars = characteristics if characteristics is not None else {"bandwidthMbps": 500}
    if multiplicity == "perSite":
        site_list = sites if sites is not None else ["site-a"]
        return [
            {
                "serviceSpecificationId": spec_id,
                "serviceRole": role,
                "multiplicity": multiplicity,
                "siteId": site,
                "characteristics": chars,
            }
            for site in site_list
        ]
    return [
        {
            "serviceSpecificationId": spec_id,
            "serviceRole": role,
            "multiplicity": multiplicity,
            "siteId": None,
            "characteristics": chars,
        }
    ]


def product_order(
    order_id: str,
    *,
    state: str = "acknowledged",
    items: list[dict[str, Any]] | None = None,
    places: list[dict[str, Any]] | None = None,
    order_relationship: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A product-ordering ``ProductOrder`` read shape (the fields the
    decomposition handler consumes — design D3/ADR-0015)."""
    resource: dict[str, Any] = {
        "id": order_id,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{order_id}",
        "@type": "ProductOrder",
        "state": state,
        "productOrderItem": items
        if items is not None
        else [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {"id": ACTIVE_PSV_ID, "version": "1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 500}
                    ],
                },
            }
        ],
        "place": places if places is not None else [{"id": "site-a", "name": "Site A"}],
    }
    if order_relationship is not None:
        resource["orderRelationship"] = order_relationship
    resource.update(extra)
    return resource


_INSERT_RUN_RE = re.compile(
    r"INSERT INTO decomposition_run\s*\((?P<cols>[^)]*)\)",
    re.IGNORECASE,
)


class _HarnessDSQL:
    """The service's in-memory fake + the deployed schema's UNIQUE
    constraints.

    The deployed ``decomposition_run`` carries ``UNIQUE(product_order_id)`` —
    the cross-entry, cross-principal idempotency guard (design D5; proven in
    the migration test ``test_decomposition_run_carries_the_unique_product_order_key``).
    The service's in-memory fake does **not** enforce it (its unit tests force
    the violation via a test hook). The harness enforces it so the contract
    suite sees the deployed behaviour: a duplicate trigger on either entry
    raises ``psycopg.errors.UniqueViolation`` and the handler rolls back and
    resolves to the original run.
    """

    def __new__(cls) -> Any:
        import psycopg

        class _Constrained(_fakedb.FakeDSQL):
            def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
                match = _INSERT_RUN_RE.search(sql)
                if match:
                    cols = [c.strip() for c in match.group("cols").split(",")]
                    if "product_order_id" in cols:
                        idx = cols.index("product_order_id")
                        value = (
                            params[idx]
                            if params is not None and idx < len(params)
                            else None
                        )
                        existing = self.tables.get("decomposition_run", [])
                        if any(
                            str(row.get("product_order_id")) == str(value)
                            for row in existing
                        ):
                            raise psycopg.errors.UniqueViolation(
                                "duplicate key value violates unique constraint "
                                '"decomposition_run_product_order_id_key"'
                            )
                return super().execute(sql, params)

        return _Constrained()


#: The customer-scoped / unrestricted role sets of the order-read permits
#: (design D2; identity-access spec).
_SCOPED_ROLES = frozenset({"customerProjectManager", "programManager"})
_UNRESTRICTED_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)

#: The order-read action and resource types of this component.
_READ_ACTION = "readServiceOrderData"
_COLLECTION_RESOURCE = "ServiceOrderCollection"
_RECORD_RESOURCES = frozenset({"ServiceOrder", "ServiceOrderDecomposition"})


def _roles_from_entities(entities: list[dict[str, Any]] | None) -> set[str]:
    """The caller's roles from the inline principal entity."""
    roles: set[str] = set()
    for entity in entities or []:
        attributes = entity.get("attributes") or {}
        role_value = attributes.get("roles") or {}
        for item in role_value.get("set") or []:
            name = item.get("string")
            if isinstance(name, str):
                roles.add(name)
    return roles


def _cedar_strings(value: Any) -> set[str]:
    """The string members of a Cedar set context value."""
    if not isinstance(value, dict):
        return set()
    return {
        item["string"]
        for item in value.get("set") or []
        if isinstance(item, dict) and isinstance(item.get("string"), str)
    }


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision and an order-read evaluator.

    With no scripted ``decision``/``raises`` (the default) the order-read
    actions are evaluated against the order-read permits (design D2/D4):
    Client → ALLOW; unrestricted users (admin, orderOperations,
    integrationEngineer, internalReadOnly, or a user holding neither scoped
    role) → ALLOW; a customer-scoped user (customerProjectManager or
    programManager and none of the four unrestricted roles) → ALLOW on
    ``ServiceOrderCollection``, and on ``ServiceOrder`` /
    ``ServiceOrderDecomposition`` only when the context carries a non-empty
    ``targetCustomers`` set intersecting ``assignedCustomers`` (else
    IMPLICIT_DENY). Other actions default ALLOW so the existing command shapes
    stay green.

    ``set_policy(decision=...)`` scripts a fixed decision for every call (or
    only the 1-based ``on_call`` index); ``set_policy(raises=...)`` scripts an
    unavailable policy service (→ 503 fail closed) the same way.
    """

    def __init__(self) -> None:
        self.decision: str | None = None
        self.raises: Exception | None = None
        self.on_call: int | None = None
        self.calls: list[dict[str, Any]] = []

    def _evaluate(
        self,
        *,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        action_id = action.get("actionId")
        if action_id != _READ_ACTION:
            # Commands and other non-order-read surfaces keep the healthy
            # default ALLOW (the suites script deny/outage when exercising
            # those paths).
            return "ALLOW"
        if principal.get("entityType") == "Client":
            return "ALLOW"
        roles = _roles_from_entities(entities)
        scoped = bool(roles & _SCOPED_ROLES) and not (roles & _UNRESTRICTED_ROLES)
        if not scoped:
            return "ALLOW"
        resource_type = resource.get("entityType")
        if resource_type == _COLLECTION_RESOURCE:
            return "ALLOW"
        if resource_type in _RECORD_RESOURCES:
            assigned = _cedar_strings(context.get("assignedCustomers"))
            targets = _cedar_strings(context.get("targetCustomers"))
            return "ALLOW" if targets and assigned & targets else "IMPLICIT_DENY"
        return "IMPLICIT_DENY"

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
        call_number = len(self.calls)
        scripted = self.on_call is None or self.on_call == call_number
        if scripted and self.raises is not None:
            raise self.raises
        if scripted and self.decision is not None:
            return IsAuthorizedResult(decision=self.decision)
        return IsAuthorizedResult(
            decision=self._evaluate(
                principal=principal,
                action=action,
                resource=resource,
                context=context,
                entities=entities,
            )
        )


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeProductOrderClient:
    """Scripted product-order reads: order id → resource, or the scripted
    exception (design §4 — the client's own 503/404 mapping is proven in the
    client's unit tests; the handler tests script outcomes)."""

    def __init__(self) -> None:
        self.orders: dict[str, Any] = {}
        self.raises: Exception | None = None
        self.calls: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.calls.append(order_id)
        if self.raises is not None:
            raise self.raises
        order = self.orders.get(order_id)
        if order is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        return order


class _FakeServiceCatalogClient:
    """Scripted evaluation + specification reads (design §4). The default:
    an active rule matching every item (one fulfillable per-site target) and
    a non-fulfillable specification for the NOT_FULFILLABLE leg."""

    def __init__(self) -> None:
        self.evaluations: dict[str, Any] = {}
        self.specifications: dict[str, Any] = {
            FULFILLABLE_SPEC_ID: {
                "id": FULFILLABLE_SPEC_ID,
                "name": "CFS_SDWAN_SITE",
                "lifecycleStatus": "active",
                "fulfillable": True,
            },
            NON_FULFILLABLE_SPEC_ID: {
                "id": NON_FULFILLABLE_SPEC_ID,
                "name": "CFS_NO_PATTERN",
                "lifecycleStatus": "active",
                "fulfillable": False,
            },
        }
        self.raises: Exception | None = None
        self.evaluation_calls: list[str] = []
        self.spec_calls: list[str] = []

    def evaluate(
        self,
        *,
        product_specification_version_id: str,
        characteristics: dict[str, Any],
        sites: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.evaluation_calls.append(product_specification_version_id)
        if self.raises is not None:
            raise self.raises
        result = self.evaluations.get(product_specification_version_id)
        if result is None:
            # The default: an active rule matching every item.
            return evaluation_result("MATCHED", results=matched_results())
        return result

    def get_specification(self, specification_id: str) -> dict[str, Any]:
        self.spec_calls.append(specification_id)
        if self.raises is not None:
            raise self.raises
        spec = self.specifications.get(specification_id)
        if spec is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"service specification '{specification_id}' does not exist",
            )
        return spec


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher and
    both clients are faked, so the M2M token path is not exercised here)."""


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_product_orders: _FakeProductOrderClient | None = None
_catalog: _FakeServiceCatalogClient | None = None
_caller: Caller = ORDER_OPERATIONS_CALLER


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, product-order and
    service-catalog clients and secrets into the seams."""
    global _conn, _policy, _publisher, _product_orders, _catalog, _caller
    _conn = _HarnessDSQL()
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _product_orders = _FakeProductOrderClient()
    _catalog = _FakeServiceCatalogClient()
    _caller = ORDER_OPERATIONS_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_product_order_client(_product_orders)
    deps.set_service_catalog_client(_catalog)
    deps.set_secrets(_FakeSecrets())


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh DSQL, policy, publisher, clients)
    so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    service orders, outbox rows, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on the run
    order.
    """
    _install_fakes()


def set_policy(
    decision: str | None = None,
    raises: Exception | None = None,
    on_call: int | None = None,
) -> None:
    """Script the policy fake's decisions (contract/security shape tests).

    ``decision="EXPLICIT_DENY"`` → every decision (or only the 1-based
    ``on_call`` index) answers accordingly (a deny → TMF 403);
    ``raises=<exception>`` → the policy service is unavailable → TMF 503 (fail
    closed). ``on_call=2`` with ``raises`` simulates an item-only outage (the
    gate call 1 evaluates normally and allows). ``clear_policy()`` removes the
    script so the order-read evaluator applies again; ``reset_harness()``
    restores a fresh evaluator and clears the recorded calls.
    """
    assert _policy is not None
    _policy.decision = decision
    _policy.raises = raises
    _policy.on_call = on_call


def clear_policy() -> None:
    """Remove any scripted override (the order-read evaluator applies again)."""
    assert _policy is not None
    _policy.decision = None
    _policy.raises = None
    _policy.on_call = None


def set_product_orders(raises: Exception | None = None) -> None:
    """Script the product-order fake (the 503 ``DependencyUnavailable`` leg).

    ``raises=<exception>`` → every order read raises it (the decomposition
    maps it to a TMF 503 and stores nothing). ``reset_harness()`` restores
    the default (empty inventory → 404 for unknown orders).
    """
    assert _product_orders is not None
    _product_orders.raises = raises


def set_catalog(raises: Exception | None = None) -> None:
    """Script the service-catalog fake (the 503 ``DependencyUnavailable``
    leg). ``raises=<exception>`` → every evaluation/spec read raises it.
    ``reset_harness()`` restores the default MATCHED evaluation.
    """
    assert _catalog is not None
    _catalog.raises = raises


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the machine-caller leg)."""
    global _caller
    _caller = caller


def product_orders() -> _FakeProductOrderClient:
    """The current fake product-order client (register orders on it)."""
    assert _product_orders is not None
    return _product_orders


def catalog() -> _FakeServiceCatalogClient:
    """The current fake service-catalog client (script evaluations on it)."""
    assert _catalog is not None
    return _catalog


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the service-ordering table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the service-ordering suite must not leak its
    table name into the other modules' runs (the CPQ-harness rule).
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
    """Make the service-ordering caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a service-ordering test can run while another component's fake (the
    identity/product-catalog/CPQ harnesses) is active, and the injected
    principal would be wrong. This context manager re-applies the
    service-ordering injection for the wrapped block and restores the previous
    ``authenticate`` afterwards, so the suite neither depends on import order
    nor leaks its fake into the other modules' runs (the m-0200 lesson; the
    CPQ-harness ``admin_caller()`` pattern).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in py-common's unit suites.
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
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "service-ordering.yaml"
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
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/serviceOrder?limit=2``).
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
        parsed = _json.loads(body_bytes.decode("utf-8"))
    return CallResult(status=status, headers=response_headers, body=parsed)