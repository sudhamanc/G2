"""WSGI adapter that serves the product-ordering Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``product_ordering.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/product-ordering.yaml`` without AWS or a
running server (the ``product_catalog_wsgi.py`` pattern).

The harness runs a *healthy order-operations* configuration by default:

- a verified **orderOperations** caller is injected in place of JWT
  verification (the JWT wiring itself is proven in
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py``). The
  fake still answers a **missing** bearer token with the TMF 401
  ``MissingToken`` (the deployed behaviour), so the contract's 401 path is
  exercised for the missing-token case; tampered/expired/wrong-audience
  tokens are unreachable here by design (the token content is not verified)
  — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (the CPQ simulator's M2M
  client for the machine-caller leg);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests;
- DSQL is the service's in-memory fake
  (``services/product-ordering/tests/fakedb.py``, loaded under a unique
  module name so it cannot collide with the other harnesses' ``fakedb``);
- the hub publisher is a fake that collects envelopes (the event-leg
  assertions are made from the collected envelopes and the outbox rows);
- the catalog client is a **scriptable** fake (``set_catalog``): an active
  version (the contract's running example), a draft version and a retired
  version (the lifecycle-demo seed id — the action-aware retired-version
  legs) by default, with a raises mode for the 503 ``CatalogUnavailable``
  leg;
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  and catalog are faked, so the M2M token path is not exercised here; it is
  covered by ``services/product-ordering/tests/test_m2m.py`` and
  ``tests/security/test_product_ordering_security.py``);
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
sys.path.insert(0, str(ROOT / "services" / "product-ordering" / "src"))

# Environment the handlers read at import — set BEFORE importing
# product_ordering.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-cpq-simulator-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-product-ordering-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-product-ordering-contract"
)
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = (
    ROOT / "services" / "product-ordering" / "tests" / "product_ordering_fakedb.py"
)
_fakedb_spec = importlib.util.spec_from_file_location(
    "product_ordering_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_ordering import catalog_client, deps, router, seed

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-po-contract"

#: The verified order-operations caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: The CPQ simulator's M2M client (the order-intake machine caller).
CPQ_M2M_CALLER = Caller(kind="client", subject="client-cpq-simulator-m2m", roles=())

#: A user holding only the customer-project-manager role (denied commands).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: The active product-specification version the fake catalog serves — the
#: contract's running example (``createProductOrder`` › happy).
ACTIVE_VERSION_ID = "6b1c2d3e-0000-4000-8000-000000000001"
#: A draft version (the non-active rejection leg).
DRAFT_VERSION_ID = "6b1c2d3e-0000-4000-8000-000000000002"
#: A retired version — the lifecycle-demo seed spec id
#: (``product_catalog.seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID``), which the
#: contract's ``retiredNewSalesVersion`` example renders against
#: (change allow-retired-versions-for-lifecycle-orders, LLD §1/§6.1).
RETIRED_VERSION_ID = "ee2ff0aa-fe4d-5c52-a316-25bac14436df"


def active_version() -> catalog_client.ProductSpecVersion:
    """The standard active version with one integer characteristic."""
    return catalog_client.ProductSpecVersion(
        id=ACTIVE_VERSION_ID,
        version="1",
        lifecycle_status="active",
        characteristics=(
            {
                "name": "bandwidthMbps",
                "valueType": "integer",
                "required": True,
                "cardinality": {"min": 1, "max": 1},
                "constraints": {"minValue": 10, "maxValue": 1000},
            },
        ),
    )


def draft_version() -> catalog_client.ProductSpecVersion:
    """A draft version of the same family (the non-active rejection leg)."""
    return catalog_client.ProductSpecVersion(
        id=DRAFT_VERSION_ID,
        version="1",
        lifecycle_status="draft",
        characteristics=(),
    )


def retired_version() -> catalog_client.ProductSpecVersion:
    """A retired version with the lifecycle-demo spec's constraint shape
    (bandwidthMbps 10–1000, LLD §6.1) — the accepted ``modify``/``delete``
    legs and the rejected ``add``/``noChange`` leg."""
    return catalog_client.ProductSpecVersion(
        id=RETIRED_VERSION_ID,
        version="1",
        lifecycle_status="retired",
        characteristics=(
            {
                "name": "bandwidthMbps",
                "valueType": "integer",
                "required": True,
                "cardinality": {"min": 1, "max": 1},
                "constraints": {"minValue": 10, "maxValue": 1000},
            },
        ),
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
    """Scripted catalog reads: version id → view, or the scripted exception.

    An unknown version id raises the same TMF 400-class error the real
    :class:`~product_ordering.catalog_client.CatalogClient` raises for a
    catalog 404 (the version does not exist — not an outage);
    ``set_catalog(raises=...)`` scripts the 503 ``CatalogUnavailable`` leg.
    """

    def __init__(self) -> None:
        self.versions: dict[str, Any] = {
            ACTIVE_VERSION_ID: active_version(),
            DRAFT_VERSION_ID: draft_version(),
            RETIRED_VERSION_ID: retired_version(),
        }
        self.raises: Exception | None = None
        self.calls: list[str] = []

    def get_version(self, version_id: str) -> catalog_client.ProductSpecVersion:
        self.calls.append(version_id)
        if self.raises is not None:
            raise self.raises
        view = self.versions.get(version_id)
        if view is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"product specification version '{version_id}' does not "
                    "exist in the published catalog"
                ),
            )
        return view


class _FakeAgreementClient:
    """Scripted agreement reads (add-intake-routing-and-agreement): id →
    TMF651 payload, or the scripted exception. An unknown id raises the
    hub's ``target-4xx`` verdict (the D13 400 path) — the same shape the
    service's unit-test fake raises, so the accept path's verification
    outcomes are reachable here (the explicit shape tests script it; the
    deployed agreement system is exercised by the dev integration suite).
    """

    def __init__(self) -> None:
        self.agreements: dict[str, Any] = {}
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def read(
        self, *, agreement_id: str, idempotency_key: str, correlation_id: str
    ) -> Any:
        self.calls.append(
            {
                "agreement_id": agreement_id,
                "idempotency_key": idempotency_key,
                "correlation_id": correlation_id,
            }
        )
        if self.raises is not None:
            raise self.raises
        payload = self.agreements.get(agreement_id)
        if payload is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="AgreementVerificationFailed",
                message=(
                    f"Agreement '{agreement_id}' referenced by the order was "
                    "rejected by the agreement system"
                ),
            )
        from product_ordering.agreement import Agreement

        return Agreement.model_validate(payload)


class _FakeInstalledBaseClient:
    """Scripted installed-base reads (add-installed-base-read-and-adopt):
    entry id → the entry payload, or the scripted exception. An unknown id
    raises the 400-shaped unknown-entry verdict (the design's mapping table —
    the same shape the service's unit-test fake raises), so the intake
    validation outcomes are reachable here (the explicit shape tests script
    it; the deployed inventory-sync read API is exercised by the dev
    integration suite).

    The default estate mirrors the design › Test design hooks seed: ``ib-1``
    is an ``active`` service entry (the lifecycle-accept target); ``ib-2`` is
    ``terminated`` (the 400-state scenario). ``set_entry``/``set_raises``
    script the rest.
    """

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {
            "ib-1": {
                "id": "ib-1",
                "@type": "Service",
                "state": "active",
                "sourceSystem": "inventory-simulator",
                "readAt": "2026-12-16T00:00:00+00:00",
            },
            "ib-2": {
                "id": "ib-2",
                "@type": "Service",
                "state": "terminated",
                "sourceSystem": "inventory-simulator",
                "readAt": "2026-12-16T00:00:00+00:00",
            },
        }
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def read_by_id(
        self,
        *,
        entry_id: str,
        inventory_type: str,
        item_label: str,
        correlation_id: str,
    ) -> Any:
        self.calls.append(
            {
                "entry_id": entry_id,
                "inventory_type": inventory_type,
                "item_label": item_label,
                "correlation_id": correlation_id,
            }
        )
        if self.raises is not None:
            raise self.raises
        payload = self.entries.get(entry_id)
        if payload is None:
            from product_ordering.installed_base import _validation_failed

            raise _validation_failed(
                item_label, entry_id, "does not exist in the installed base"
            )
        from product_ordering.installed_base import InstalledBaseEntry, entry_state

        entry = InstalledBaseEntry.model_validate(payload)
        return entry, entry_state(payload, inventory_type)


class _FakeProjectManagementClient:
    """Scripted project-management release-view reads (child-order intake,
    task 3.3/3.4; task 8.2 contract harness; umbrella-revision intake,
    F-01/F-02).

    ``views`` maps project id → the ``ProjectReleaseView`` payload for the
    **project-scoped** read; a missing project raises the permanent validation
    error (the 400/409 mapping). ``order_views`` maps supplemented umbrella
    order id → the payload for the **order-scoped** read
    (``get_release_view_for_order``); a missing order raises the client's
    order-scoped-404 mapping, the retryable 503
    ``ProjectManagementUnavailable``. ``raises`` scripts the outage shapes
    (mapped to 503 with nothing stored)."""

    def __init__(self) -> None:
        self.views: dict[str, dict[str, Any]] = {}
        self.order_views: dict[str, dict[str, Any]] = {}
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def get_release_view(self, project_id: str, *, correlation_id: str = "") -> Any:
        from product_ordering.project_client import ProjectReleaseView

        self.calls.append(
            {
                "kind": "project",
                "project_id": project_id,
                "correlation_id": correlation_id,
            }
        )
        if self.raises is not None:
            raise self.raises
        payload = self.views.get(project_id)
        if payload is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidReference",
                message=f"project reference '{project_id}' does not exist",
            )
        return ProjectReleaseView.model_validate(payload)

    def get_release_view_for_order(
        self, order_id: str, *, correlation_id: str = ""
    ) -> Any:
        from product_ordering.project_client import ProjectReleaseView

        self.calls.append(
            {"kind": "order", "order_id": order_id, "correlation_id": correlation_id}
        )
        if self.raises is not None:
            raise self.raises
        payload = self.order_views.get(order_id)
        if payload is None:
            # Order-scoped 404 (the order is not yet linked to a project) maps
            # to the retryable 503 ProjectManagementUnavailable.
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="ProjectManagementUnavailable",
                message=(
                    f"product order '{order_id}' is not linked to a project yet; "
                    "retry with the same idempotency key"
                ),
            )
        return ProjectReleaseView.model_validate(payload)


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher and
    catalog are faked, so the M2M token path is not exercised here)."""


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_catalog: _FakeCatalog | None = None
_agreement: _FakeAgreementClient | None = None
_installed_base: _FakeInstalledBaseClient | None = None
_project_client: _FakeProjectManagementClient | None = None
_caller: Caller = ORDER_OPERATIONS_CALLER


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, catalog, agreement
    client, installed-base client, project-management client and secrets into
    the seams."""
    global _conn, _policy, _publisher, _catalog, _agreement, _installed_base, _caller
    global _project_client
    _conn = _fakedb.FakeDSQL()
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _catalog = _FakeCatalog()
    _agreement = _FakeAgreementClient()
    _installed_base = _FakeInstalledBaseClient()
    _project_client = _FakeProjectManagementClient()
    _caller = ORDER_OPERATIONS_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_catalog_client(_catalog)
    deps.set_agreement_client(_agreement)
    deps.set_installed_base_client(_installed_base)
    deps.set_project_management_client(_project_client)
    deps.set_secrets(_FakeSecrets())


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh DSQL, policy, publisher, catalog)
    so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    orders, outbox rows, idempotency records) leak into the next operation's
    generated cases and the suite's result depends on the run order.
    """
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the command answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_catalog(raises: Exception | None = None) -> None:
    """Script the catalog fake (the 503 ``CatalogUnavailable`` leg).

    ``raises=<exception>`` → every catalog read raises it (the accept path
    maps it to a TMF 503 and stores nothing). ``reset_harness()`` restores
    the default active/draft versions.
    """
    assert _catalog is not None
    _catalog.raises = raises


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the machine-caller leg)."""
    global _caller
    _caller = caller


def seed_default_rules() -> None:
    """Seed the shipped default intake rule set (the real ``seed.seed`` —
    the ContentSeed rows: five routing rules + two contracted-value
    validation rules) into the harness's in-memory DSQL.

    The contract tests call this for the scenarios that need the default
    rule set (routing rejection, default-rule readability, contracted-value
    validation); ``reset_harness()`` starts from an empty rule set so the
    generated cases are not influenced by seeded rows.
    """
    seed.seed(_conn)


def agreement_client() -> _FakeAgreementClient:
    """The scripted agreement client (the D13 verification legs)."""
    assert _agreement is not None
    return _agreement


def installed_base_client() -> _FakeInstalledBaseClient:
    """The scripted installed-base client (the lifecycle-intake validation
    legs — add-installed-base-read-and-adopt)."""
    assert _installed_base is not None
    return _installed_base


def project_management_client() -> _FakeProjectManagementClient:
    """The scripted project-management release-view client (child-order
    intake — task 3.3/3.4)."""
    assert _project_client is not None
    return _project_client


def set_project_management_client(raises: Exception | None = None) -> None:
    """Script the project-management client's outage shapes (the 503
    ``ProjectManagementUnavailable`` leg)."""
    assert _project_client is not None
    _project_client.raises = raises


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def catalog_calls() -> list[str]:
    """The version ids the fake catalog client was asked for."""
    assert _catalog is not None
    return _catalog.calls


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the product-ordering table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the product-ordering suite must not leak its table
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
    """Make the product-ordering caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a product-ordering test can run while another component's fake (the
    identity/product-catalog/CPQ harnesses) is active, and the injected
    principal would be wrong. This context manager re-applies the
    product-ordering injection for the wrapped block and restores the previous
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "product-ordering.yaml"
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

    ``path`` may carry a query string (``/productOrder?limit=2``).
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
