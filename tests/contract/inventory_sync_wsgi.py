"""WSGI adapter that serves the inventory-sync Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``inventory_sync.router.handler`` and translates the proxy result back
into a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/inventory-sync.yaml`` without AWS or a running
server (the ``product_ordering_wsgi.py`` pattern).

The harness runs a *healthy order-operations* configuration by default:

- a verified **order-operations** caller is injected in place of JWT
  verification (the JWT wiring itself is proven in
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py``). The fake
  still answers a **missing** bearer token with the TMF 401 ``MissingToken``
  (the deployed behaviour), so the contract's 401 path is exercised for the
  missing-token case; tampered/expired/wrong-audience tokens are unreachable
  here by design (the token content is not verified) — they are covered by the
  unit suites. :func:`set_caller` switches the injected principal (the PM
  caller for the 403 leg, the submitter M2M client for the machine-caller leg);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the test modules script ``EXPLICIT_DENY`` (→ 403)
  and a raise (→ 503 fail closed) for the explicit shape tests;
- DSQL is the service's in-memory fake
  (``services/inventory-sync/tests/fakedb.py``, loaded under a unique module
  name so it cannot collide with the other harnesses' ``fakedb``), seeded with
  the **migration custom resource's seed**: product/service → the simulator
  registry entry ``inventory-simulator``, resource → NULL (the explicit
  unassigned marker — the spec's "unassigned type rejected" scenario);
- the hub seam is a **scriptable** fake (``set_seam``): it records every
  invoke/poll and answers a scripted ``ConnectorResult`` (default ``accepted``
  — the healthy inline-dispatch outcome); the completed / failed-retryable /
  failed-permanent outcomes are scriptable for the explicit shape tests;
- the hub publisher is a fake that collects envelopes (the event-leg
  assertions are made from the collected envelopes and the outbox rows);
- the Secrets Manager seam is a **sentinel** fake: the M2M client secret and
  the receiver callback HMAC secret carry sentinel values that the security
  suite asserts appear in no log record, response body or exception message
  (T-10/T-26). The callback route verifies signatures against the receiver
  sentinel, so the explicit callback tests sign with it;
- the idempotency table is a moto-backed DynamoDB created by the test module's
  module-scoped fixture (its own table name, isolated from the other
  harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at import (a
  shared global other modules read — the CPQ-harness rule); each test module
  sets/restores it around its own runs.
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only fakedb is loaded
# below under a UNIQUE module name — several services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process (the product-ordering-harness rule).
sys.path.insert(0, str(ROOT / "services" / "inventory-sync" / "src"))

# Environment the handlers read at import — set BEFORE importing
# inventory_sync.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-inventory-sync-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-inventory-sync-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-inventory-sync-contract")
# The fail-closed toggle must never be set in a healthy configuration (TM-20).
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "inventory-sync" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "inventory_sync_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from inventory_sync import deps, router
from inventory_sync.hub_adapter import ConnectorResult, PollResult

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]


class ContractDSQL(_fakedb.FakeDSQL):
    """FakeDSQL with the migrations' ``DEFAULT now()`` columns applied.

    The in-memory fake has no SQL column defaults; real DSQL fills
    ``created_at``/``updated_at`` (``DEFAULT now()`` on
    ``inventory_update``/``inventory_projection``/``inventory_fallout``). The
    harness applies them on insert so serialized resources carry the
    contract-required timestamps (the identity-harness ``ContractDSQL``
    precedent).
    """

    _DEFAULT_NOW: ClassVar[dict[str, tuple[str, ...]]] = {
        "inventory_update": ("created_at", "updated_at"),
        "inventory_projection": ("created_at", "updated_at"),
        "inventory_fallout": ("created_at",),
        # The adoption tables (add-installed-base-read-and-adopt) carry
        # ``DEFAULT now()`` on created_at/updated_at like every other table —
        # without them the serialized AdoptionBatch/AdoptionEntry resources
        # carry a null createdAt and violate the contract (ST108).
        "adoption_batch": ("created_at", "updated_at"),
        "adoption_entry": ("created_at", "updated_at"),
    }

    def _insert(self, match: Any, params: tuple[Any, ...]) -> Any:
        result = super()._insert(match, params)
        table = match.group("table")
        defaults = self._DEFAULT_NOW.get(table)
        if defaults and self.tables.get(table):
            row = self.tables[table][-1]
            now = datetime.now(UTC)
            for column in defaults:
                row.setdefault(column, now)
        return result


#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-is-contract"

#: The sentinel M2M client secret (the security suite asserts it appears in no
#: log record, response body or exception message — T-10/T-26).
SENTINEL_M2M_SECRET = "SENTINEL-M2M-SECRET-DO-NOT-LEAK-4f3a9c2e1b7d"

#: The sentinel receiver callback HMAC secret (the security suite asserts it
#: appears in no log record, response body or exception message — T-9/T-10).
SENTINEL_CALLBACK_SECRET = "SENTINEL-CALLBACK-SECRET-DO-NOT-LEAK-8e2d7b4a6c1f"

#: The verified order-operations caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: A user holding only the customer-project-manager role (denied commands).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: The submitter system client (the future orchestration caller's M2M client,
#: pinned by client id — the publish-binding pattern).
SUBMITTER_M2M_CALLER = Caller(
    kind="client", subject="client-inventory-sync-m2m", roles=()
)

#: The seeded source-of-truth assignment target (the migration custom
#: resource's seed: product/service → the simulator registry entry).
ASSIGNED_SYSTEM_ID = "inventory-simulator"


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


class _ScriptedHubSeam:
    """The hub seam fake: records every invoke/poll, answers a scripted
    ``ConnectorResult`` (healthy default: ``accepted`` — the instruction moves
    to ``sent``). The completed / failed-retryable / failed-permanent outcomes
    are scriptable via :func:`set_seam`.

    **Read-aware default (add-installed-base-read-and-adopt):** the installed-
    base read operations (``get{Type}InventoryById`` / ``list{Type}Inventory``)
    answer a healthy ``completed`` result by default — an empty collection for
    the list operations and a schema-valid entry for the by-id operations —
    because the read handlers map a non-completed result to the declared 503
    ``SourceSystemUnavailable`` (which Schemathesis's ST101 server-error check
    flags even though the contract declares it). Per-operation overrides are
    scriptable via ``set_seam(read_results={operation: result})`` — the
    explicit shape tests use them for the 404 / 503 / malformed legs. The
    write operations (``applyInventoryUpdate`` …) keep the ``accepted``
    default.
    """

    #: The by-id read operations and the schema-valid entry each answers by
    #: default (the handler stamps ``sourceSystem``/``readAt`` itself).
    _READ_BY_ID_DEFAULTS: ClassVar[dict[str, dict[str, Any]]] = {
        "getProductInventoryById": {
            "id": "prod-seed-0001",
            "@type": "Product",
            "status": "active",
        },
        "getServiceInventoryById": {
            "id": "svc-seed-0001",
            "@type": "Service",
            "state": "active",
        },
        "getResourceInventoryById": {
            "id": "res-seed-0001",
            "@type": "Resource",
            "usageState": "active",
        },
    }

    #: The list read operations answer an empty collection by default.
    _READ_LIST_OPERATIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "listProductInventory",
            "listServiceInventory",
            "listResourceInventory",
        }
    )

    def __init__(self) -> None:
        self.invoke_result: ConnectorResult | None = None
        self.poll_result: PollResult | None = None
        self.invoke_raises: Exception | None = None
        self.read_results: dict[str, ConnectorResult] = {}
        self.invocations: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []

    def _read_default(self, operation: str) -> ConnectorResult | None:
        scripted = self.read_results.get(operation)
        if scripted is not None:
            return scripted
        if operation in self._READ_LIST_OPERATIONS:
            return ConnectorResult(
                status="completed", external_ref=None, data={"value": []}, error=None
            )
        entry = self._READ_BY_ID_DEFAULTS.get(operation)
        if entry is not None:
            return ConnectorResult(
                status="completed", external_ref=None, data=dict(entry), error=None
            )
        return None

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult:
        self.invocations.append(
            {
                "system_id": system_id,
                "operation": operation,
                "payload": payload,
                "idempotency_key": idempotency_key,
                "correlation_id": correlation_id,
            }
        )
        if self.invoke_raises is not None:
            raise self.invoke_raises
        read_default = self._read_default(operation)
        if read_default is not None:
            return read_default
        if self.invoke_result is not None:
            return self.invoke_result
        return ConnectorResult(
            status="accepted",
            external_ref="inv-contract-000001",
            data=None,
            error=None,
        )

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult:
        self.polls.append(
            {
                "system_id": system_id,
                "operation": operation,
                "external_ref": external_ref,
                "correlation_id": correlation_id,
            }
        )
        return self.poll_result or PollResult(
            status="pending", data=None, confirmed_at=None
        )


class _SentinelSecrets:
    """The Secrets Manager fake with sentinel values (never leaked — the
    security suite asserts it)."""

    def __init__(self) -> None:
        self.values = {
            "galaxy/dev/inventory-sync/m2m-client-secret": SENTINEL_M2M_SECRET,
            "galaxy/dev/inventory-sync/callback-hmac": SENTINEL_CALLBACK_SECRET,
        }
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        value = self.values.get(SecretId)
        if value is None:
            raise KeyError(SecretId)
        return {"SecretString": value}


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_seam: _ScriptedHubSeam | None = None
_secrets: _SentinelSecrets | None = None
_caller: Caller = ORDER_OPERATIONS_CALLER


def _seed_assignments(conn: Any) -> None:
    """The migration custom resource's seed: product/service → the simulator
    registry entry, resource → NULL (the explicit unassigned marker)."""
    conn.seed(
        "inventory_assignment",
        [
            {
                "inventory_type": "product",
                "system_id": ASSIGNED_SYSTEM_ID,
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "service",
                "system_id": ASSIGNED_SYSTEM_ID,
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "resource",
                "system_id": None,
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": None,
            },
        ],
    )


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, hub seam and secrets
    into the seams."""
    global _conn, _policy, _publisher, _seam, _secrets, _caller
    _conn = ContractDSQL()
    _seed_assignments(_conn)
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _seam = _ScriptedHubSeam()
    _secrets = _SentinelSecrets()
    _caller = ORDER_OPERATIONS_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_hub_seam(_seam)
    deps.set_secrets(_secrets)


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL, policy, publisher, hub
    seam, secrets) so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    instructions, outbox rows, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on the run
    order.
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


def set_seam(
    *,
    invoke_result: ConnectorResult | None = None,
    poll_result: PollResult | None = None,
    invoke_raises: Exception | None = None,
    read_results: dict[str, ConnectorResult] | None = None,
) -> None:
    """Script the hub seam fake's answers (the explicit shape tests).

    ``invoke_result`` — the ``ConnectorResult`` every non-read invoke answers
    (the completed / failed-retryable / failed-permanent outcomes); ``None``
    keeps the healthy ``accepted`` default. ``read_results`` — per-operation
    overrides for the installed-base read operations (the 404 / 503 /
    malformed legs); an operation absent from the map keeps the read-aware
    healthy default (empty collection / schema-valid entry). ``reset_harness()``
    restores both.
    """
    assert _seam is not None
    if invoke_result is not None:
        _seam.invoke_result = invoke_result
    if poll_result is not None:
        _seam.poll_result = poll_result
    if invoke_raises is not None:
        _seam.invoke_raises = invoke_raises
    if read_results is not None:
        _seam.read_results.update(read_results)


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the 403 and machine-caller legs)."""
    global _caller
    _caller = caller


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def hub_invocations() -> list[dict[str, Any]]:
    """The invokes the fake hub seam received (outbound-body assertions)."""
    assert _seam is not None
    return _seam.invocations


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


def secrets_fake() -> _SentinelSecrets:
    """The sentinel Secrets Manager fake (the leak-assertion suite)."""
    assert _secrets is not None
    return _secrets


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the inventory-sync table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the inventory-sync suite must not leak its table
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
    """Make the inventory-sync caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so an inventory-sync test can run while another component's fake is
    active, and the injected principal would be wrong. This context manager
    re-applies the inventory-sync injection for the wrapped block and restores
    the previous ``authenticate`` afterwards, so the suite neither depends on
    import order nor leaks its fake into the other modules' runs (the
    product-ordering-harness ``caller_injection()`` pattern).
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "inventory-sync.yaml"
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

    ``path`` may carry a query string (``/inventoryUpdate?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON and HMAC-signature cases — the signature is over the
    raw bytes). The default headers carry a bearer token (the harness injects
    the caller); pass ``headers={"Authorization": None}`` to send no bearer
    and exercise the 401 path.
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
