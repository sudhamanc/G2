"""WSGI adapter that serves the model-registry Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``model_registry.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/model-registry.yaml`` without AWS or a
running server (the ``party_account_wsgi.py`` pattern).

The harness runs a *healthy admin* configuration by default:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (the non-admin user /
  M2M client legs);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests. The **real-Cedar** verification of the deployed policy set
  (``name/modelRegistryRead`` + the adminFullAccess blanket) is
  ``tests/security/test_model_registry_security.py``;
- DSQL is the service's in-memory fake
  (``services/model-registry/tests/fakedb.py``, loaded under a unique module
  name so it cannot collide with the other harnesses' ``fakedb``), seeded
  with the demo inventory: profiles ``reasoning`` (fallback ``fast``),
  ``fast``, ``off`` (inactive) and ``dangling`` (secret reference to a secret
  the fake does not hold), one binding (``order-intake`` → ``reasoning``) and
  one audit entry;
- the Secrets Manager seam is an in-memory fake holding the values for
  ``reasoning``/``fast``/``off`` (``dangling``'s reference is deliberately
  missing — the ``SecretReferenceMissing`` leg);
- the hub publisher is a fake that collects envelopes;
- the connectivity probe's resolver/transport seams return a public IP and a
  200 (the healthy leg); the security suite scripts the failure legs.

There is **no idempotency gateway** in this component (design D4: the
natural-key unique constraint is the no-duplicate guarantee), so no DynamoDB
table or moto fixture is needed.
"""

from __future__ import annotations

import base64
import contextlib
import http
import importlib.util
import io
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only fakedb is
# loaded below under a UNIQUE module name — several services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process.
sys.path.insert(0, str(ROOT / "services" / "model-registry" / "src"))

# Environment the handlers read at import — set BEFORE importing
# model_registry.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-model-registry-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("GALAXY_MODEL_SECRET_PREFIX", "galaxy-model-")
os.environ.setdefault("GALAXY_CONNECTIVITY_TEST_TIMEOUT_S", "5")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-model-registry-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-model-registry-contract"
)
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "model-registry" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "model_registry_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from model_registry import deps, router

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The verified admin caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
ADMIN_CALLER = Caller(
    kind="user", subject="admin-contract-sub", roles=("admin",)
)

#: An authenticated user WITHOUT the admin role (the 403 legs).
NONADMIN_CALLER = Caller(
    kind="user", subject="plain-contract-sub", roles=("viewer",)
)

#: An M2M client principal (reads allowed via ``name/modelRegistryRead``;
#: every admin action denies — the deployed Cedar semantics).
CLIENT_CALLER = Caller(kind="client", subject="client-agent-runtime", roles=())

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
REASONING_ID = uuid.UUID("9c1f4a2e-0000-4000-8000-000000000001")
FAST_ID = uuid.UUID("9c1f4a2e-0000-4000-8000-000000000002")
OFF_ID = uuid.UUID("9c1f4a2e-0000-4000-8000-000000000003")
DANGLING_ID = uuid.UUID("9c1f4a2e-0000-4000-8000-000000000004")
BINDING_ID = uuid.UUID("4d8e2b1a-0000-4000-8000-000000000001")
AUDIT_ID = uuid.UUID("7a6b5c4d-0000-4000-8000-000000000001")
#: Deliberately in the past: entries the handlers create during a run carry
#: ``now()``, so the seeded rows are always older — the audit trail's
#: newest-first order is deterministic regardless of the run clock.
SEED_TS = datetime(2020, 1, 1, 10, 0, 0, tzinfo=UTC)

#: The demo secret references (all carry the platform prefix the validation
#: accepts). ``galaxy-model-gone`` is deliberately NOT in the fake secrets —
#: the ``dangling`` profile's ``SecretReferenceMissing`` leg.
REASONING_SECRET = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-reasoning-a1b2c3"
FAST_SECRET = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-fast-d4e5f6"
OFF_SECRET = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-off-g7h8i9"
DANGLING_SECRET = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-gone-z9y8x7"


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW. The real-Cedar evaluation
    of the deployed policy set lives in the security suite, not here.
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


class _FakeSecrets:
    """In-memory Secrets Manager fake (the demo secret values; ``dangling``'s
    reference is deliberately missing)."""

    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets
        self.describe_calls: list[str] = []
        self.value_calls: list[str] = []

    def describe_secret(self, *, SecretId: str) -> dict[str, Any]:
        self.describe_calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
                "DescribeSecret",
            )
        return {"Name": SecretId}

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        self.value_calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
                "GetSecretValue",
            )
        return {"SecretString": self.secrets[SecretId]}


class _RecordingTransport:
    """The probe's transport seam: records calls, returns 200 (healthy)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], float]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], timeout: float
    ) -> int:
        self.calls.append((method, url, headers, timeout))
        return 200


def _public_resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
    """The probe's resolver seam: a public IP (tests bypass real DNS)."""
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_secrets: _FakeSecrets | None = None
_transport: _RecordingTransport | None = None
_caller: Caller = ADMIN_CALLER


def _seed(conn: Any) -> None:
    """Seed the demo inventory the handlers (and the contract examples) use."""
    conn.seed(
        "model_registry_profile",
        [
            {
                "id": REASONING_ID,
                "name": "reasoning",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o",
                "auth_type": "apiKey",
                "secret_reference": REASONING_SECRET,
                "timeout_seconds": 60,
                "max_tokens": 4096,
                "fallback_profile_name": "fast",
                "state": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": FAST_ID,
                "name": "fast",
                "provider": "anthropic",
                "base_url": "https://api.anthropic.com",
                "model_id": "claude-3-5-haiku-20241022",
                "auth_type": "apiKey",
                "secret_reference": FAST_SECRET,
                "timeout_seconds": 30,
                "max_tokens": 2048,
                "fallback_profile_name": None,
                "state": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": OFF_ID,
                "name": "off",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o-mini",
                "auth_type": "apiKey",
                "secret_reference": OFF_SECRET,
                "timeout_seconds": 30,
                "max_tokens": 1024,
                "fallback_profile_name": None,
                "state": "inactive",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": DANGLING_ID,
                "name": "dangling",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o",
                "auth_type": "apiKey",
                "secret_reference": DANGLING_SECRET,
                "timeout_seconds": 30,
                "max_tokens": 1024,
                "fallback_profile_name": None,
                "state": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "model_registry_binding",
        [
            {
                "id": BINDING_ID,
                "agent": "order-intake",
                "profile_name": "reasoning",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "model_registry_audit",
        [
            {
                "id": AUDIT_ID,
                "actor": "admin-contract-sub",
                "actor_kind": "user",
                "action": "profile.update",
                "target_type": "modelProfile",
                "target_id": str(REASONING_ID),
                "target_name": "reasoning",
                "changed_fields": None,
                "correlation_id": "corr-contract-seed",
                "created_at": SEED_TS,
            },
        ],
    )


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, secrets and the
    probe seams into the deps."""
    global _conn, _policy, _publisher, _secrets, _transport, _caller
    _conn = _fakedb.FakeDSQL()
    _seed(_conn)
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _secrets = _FakeSecrets(
        {
            REASONING_SECRET: "sk-REASONING-SENTINEL-DO-NOT-LEAK",
            FAST_SECRET: "sk-FAST-SENTINEL-DO-NOT-LEAK",
            OFF_SECRET: "sk-OFF-SENTINEL-DO-NOT-LEAK",
        }
    )
    _transport = _RecordingTransport()
    _caller = ADMIN_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_secrets(_secrets)
    deps.set_transport(_transport)
    deps.set_resolver(_public_resolver)


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL, policy, publisher,
    secrets, transport) so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    profiles/bindings, outbox rows, audit entries) leak into the next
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


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the non-admin / client legs)."""
    global _caller
    _caller = caller


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def secrets_client() -> _FakeSecrets:
    """The fake Secrets Manager client (the value-fetch assertions)."""
    assert _secrets is not None
    return _secrets


def probe_transport() -> _RecordingTransport:
    """The probe's transport seam (the provider-call assertions)."""
    assert _transport is not None
    return _transport


def dsql() -> Any:
    """The current in-memory DSQL connection (row-level assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the model-registry caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a model-registry test can run while another component's fake (the
    party-account/service-ordering/CPQ harnesses) is active, and the injected
    principal would be wrong. This context manager re-applies the
    model-registry injection for the wrapped block and restores the previous
    ``authenticate`` afterwards, so the suite neither depends on import order
    nor leaks its fake into the other modules' runs (the m-0200 lesson; the
    service-ordering/CPQ-harness ``caller_injection()`` pattern).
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "model-registry.yaml"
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

    ``path`` may carry a query string (``/modelProfile?limit=2``).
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

    # Invoke the router directly (the WSGI ``app`` path is what Schemathesis
    # drives; this helper returns the parsed result for the explicit shape
    # tests).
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