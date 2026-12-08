"""WSGI adapter that serves the billing-bridge Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``billing_bridge.router.handler`` and translates the proxy result back
into a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/billing-bridge.yaml`` without AWS or a running
server (the ``party_account_wsgi.py`` pattern).

The harness runs a *healthy* configuration by default:

- a verified caller is injected in place of JWT verification (the JWT wiring
  itself is proven in ``packages/py-common/tests/test_auth.py`` and
  ``test_handler.py``). The fake still answers a **missing** bearer token with
  the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's 401
  path is exercised for the missing-token case; tampered/expired/wrong-audience
  tokens are unreachable here by design — they are covered by the unit suites.
  :func:`set_caller` switches the injected principal (the order-operations user
  and the M2M client for the gated legs);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests. The **deployed-Cedar** verification (order-operations accepted,
  non-action user denied, system client denied on retry, publisher binding) is
  ``tests/security/test_billing_bridge_security.py``;
- DSQL is the service's in-memory fake
  (``services/billing-bridge/tests/fakedb.py``, loaded under a unique module
  name so it cannot collide with the other harnesses' ``fakedb``);
- the hub seam is a **scriptable** fake (``set_seam``): the default answers an
  ``accepted`` dispatch with an external ref (the inline dispatch then records
  the PONR ``sent`` transition); ``set_seam(result=...)`` / ``set_seam(raises=
  ...)`` script the completed/failed legs;
- the registry resolver is **scriptable** (``set_registry``): one live
  ``billing`` entry (``nrm-simulator``) by default; the zero/many/unavailable
  legs are scripted by the explicit tests;
- the product-catalog fake serves the billable / not-billable specs;
- the hub publisher is a fake that collects envelopes (the AsyncAPI envelope
  validation consumes them);
- the Secrets Manager seam is a fake holding sentinel values (the M2M client
  secret and the RECEIVER callback HMAC secret — the harness signs the
  callback legs with the latter; the values are sentinels, never real
  credentials);
- the idempotency table is a moto-backed DynamoDB created by the contract test
  module's module-scoped fixture. ``IDEMPOTENCY_TABLE_NAME`` is deliberately
  NOT set at import (a shared global other modules read — the CPQ-harness
  rule); each test module sets/restores it around its own runs.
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
sys.path.insert(0, str(ROOT / "services" / "billing-bridge" / "src"))

# Environment the handlers read at import — set BEFORE importing
# billing_bridge.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-bb-contract"
)
os.environ.setdefault(
    "GALAXY_AUTH_AUDIENCE", "client-web,client-billing-bridge-m2m"
)
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-bb-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-billing-bridge-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-billing-bridge-contract"
)
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "billing-bridge" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "billing_bridge_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.policy import IsAuthorizedResult  # noqa: E402

from billing_bridge import deps, router  # noqa: E402
from billing_bridge.hub_adapter import ConnectorResult  # noqa: E402

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-bb-contract"

#: The API base path (contracts/openapi/billing-bridge.yaml › servers).
BASE = "/tmf-api/billingBridgeManagement/v5"

#: The dedicated M2M submitter client id (the stack's ``submitterClientId``
#: stand-in — the named-Client Cedar permit).
SUBMITTER_CLIENT_ID = "client-billing-bridge-m2m"

#: The M2M publisher client id (the stack's ``m2mClientId`` stand-in — the
#: publish-binding permit pins it to ``sourceComponent == "billing-bridge"``).
PUBLISHER_CLIENT_ID = "client-billing-bridge-publisher-m2m"

#: The verified M2M submitter caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
SUBMITTER_M2M_CALLER = Caller(
    kind="client", subject=SUBMITTER_CLIENT_ID, roles=()
)

#: A user holding only the order-operations role (the retry's operator).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("order-operations",)
)

#: A user holding no billing action (denied the commands by the deployed
#: Cedar set).
NO_ACTION_USER_CALLER = Caller(
    kind="user", subject="plain-contract-sub", roles=("customerProjectManager",)
)

#: ANY OTHER Client principal — the named-Client permits must NOT cover it.
OTHER_CLIENT_CALLER = Caller(kind="client", subject="client-someone-else-m2m", roles=())

#: The sentinel receiver callback HMAC secret (the harness signs the callback
#: legs with it; a sentinel — never a real credential).
RECEIVER_SECRET = "contract-receiver-callback-secret-do-not-leak"

#: The sentinel M2M client secret (never read on the faked paths; the
#: sentinel-absence assertions use it).
M2M_SECRET = "contract-m2m-secret-do-not-leak"


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW. The deployed-Cedar
    evaluation lives in the security suite, not here.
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


class _FakeHubSeam:
    """The hub seam fake: a scriptable invoke result (default: an ``accepted``
    dispatch with an external ref — the inline dispatch records the PONR
    ``sent`` transition)."""

    def __init__(self) -> None:
        self.result: ConnectorResult = ConnectorResult(
            status="accepted",
            external_ref="ch-contract-000001",
            data=None,
            error=None,
        )
        self.raises: Exception | None = None
        self.invocations: list[dict[str, Any]] = []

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
        if self.raises is not None:
            raise self.raises
        return self.result

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> Any:
        raise NotImplementedError("the contract harness does not poll")


class _FakeRegistryResolver:
    """The registry-resolution fake: the live ``billing`` entries (one by
    default), or a scripted unavailability."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = [{"id": "nrm-simulator"}]
        self.raises: Exception | None = None

    def resolve(self) -> list[dict[str, Any]]:
        if self.raises is not None:
            raise self.raises
        return list(self.entries)

    def reset_cache(self) -> None:
        pass


class _FakeCatalog:
    """The product-catalog fake: the billable / not-billable specs."""

    def __init__(self) -> None:
        self.specs: dict[str, dict[str, Any] | None] = {
            "spec-billable": {
                "id": "spec-billable",
                "characteristics": [{"name": "billable", "valueType": "boolean"}],
            },
            "spec-not-billable": {
                "id": "spec-not-billable",
                "characteristics": [
                    {
                        "name": "billable",
                        "valueType": "boolean",
                        "constraints": {"allowedValues": [False]},
                    }
                ],
            },
        }
        self.raises: Exception | None = None

    def get_product_specification(self, spec_id: str) -> dict[str, Any] | None:
        if self.raises is not None:
            raise self.raises
        return self.specs.get(spec_id)

    def reset_cache(self) -> None:
        pass


class _FakeSecrets:
    """The fake Secrets Manager client: the sentinel M2M client secret and
    the sentinel RECEIVER callback HMAC secret (the harness signs the callback
    legs with the latter)."""

    def __init__(self) -> None:
        self.values = {
            "galaxy/dev/billing-bridge/m2m-client-secret": M2M_SECRET,
            "galaxy/dev/billing-bridge/callback-hmac": RECEIVER_SECRET,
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
_seam: _FakeHubSeam | None = None
_registry: _FakeRegistryResolver | None = None
_catalog: _FakeCatalog | None = None
_secrets: _FakeSecrets | None = None
_caller: Caller = SUBMITTER_M2M_CALLER


def _install_fakes() -> None:
    """Wire the fakes into every ``deps.py`` seam."""
    global _conn, _policy, _publisher, _seam, _registry, _catalog, _secrets, _caller
    _conn = _fakedb.FakeDSQL()
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _seam = _FakeHubSeam()
    _registry = _FakeRegistryResolver()
    _catalog = _FakeCatalog()
    _secrets = _FakeSecrets()
    _caller = SUBMITTER_M2M_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_hub_seam(_seam)
    deps.set_registry_resolver(_registry)
    deps.set_catalog(_catalog)
    deps.set_secrets(_secrets)


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh DSQL, policy, publisher, seam,
    registry, catalog) so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    instructions, outbox rows, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on the run
    order.
    """
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the operation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_registry(
    entries: list[dict[str, Any]] | None = None, raises: Exception | None = None
) -> None:
    """Script the registry resolver (the zero/many/unavailable legs)."""
    assert _registry is not None
    if entries is not None:
        _registry.entries = entries
    if raises is not None:
        _registry.raises = raises


def set_seam(
    result: ConnectorResult | None = None, raises: Exception | None = None
) -> None:
    """Script the hub seam's invoke result (the completed/failed legs)."""
    assert _seam is not None
    if result is not None:
        _seam.result = result
    if raises is not None:
        _seam.raises = raises


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the operator / machine legs)."""
    global _caller
    _caller = caller


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected."""
    assert _publisher is not None
    return _publisher.published


def seam_invocations() -> list[dict[str, Any]]:
    """The hub-seam invocations the fake recorded (the same-key assertion)."""
    assert _seam is not None
    return _seam.invocations


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def secrets_fake() -> _FakeSecrets:
    """The fake Secrets Manager client (the sentinel-absence assertions)."""
    assert _secrets is not None
    return _secrets


def dsql() -> Any:
    """The current in-memory DSQL connection (row-level assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the billing-bridge table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the billing-bridge suite must not leak its table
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
    """Make the billing-bridge caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a billing-bridge test can run while another component's fake is active,
    and the injected principal would be wrong. This context manager re-applies
    the billing-bridge injection for the wrapped block and restores the
    previous ``authenticate`` afterwards (the m-0200 lesson).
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "billing-bridge.yaml"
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
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/billingInstruction?limit=1``).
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
        environ["CONTENT_LENGTH"] = str(len(payload))
        environ["CONTENT_TYPE"] = content_type

    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    raw = result.get("body") or ""
    try:
        parsed: Any = _json.loads(raw) if raw else None
    except _json.JSONDecodeError:
        parsed = raw
    response_headers = {
        str(key).lower(): str(value)
        for key, value in (result.get("headers") or {}).items()
    }
    return CallResult(status=status_code, headers=response_headers, body=parsed)


def sign_callback(body: str, *, secret: str = RECEIVER_SECRET, timestamp: str | None = None) -> tuple[str, str]:
    """The ``(timestamp, signature)`` pair for a signed callback: HMAC-SHA256
    over ``"<timestamp>.<body>"`` (the platform's callback-signing
    convention — the harness mirrors the hub's signer)."""
    import hashlib
    import hmac
    import time

    ts = timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    signature = hmac.new(
        secret.encode("utf-8"), f"{ts}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    return ts, signature
