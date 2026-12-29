"""WSGI adapter that serves the integration-hub Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``integration_hub.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/integration-hub.yaml`` without AWS or a
running server (the ``product_ordering_wsgi.py`` pattern).

The harness runs a **healthy integration-engineer** configuration by default:

- a verified **integrationEngineer** caller is injected in place of JWT
  verification (the JWT wiring itself is proven in
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py``). The
  fake still answers a **missing** bearer token with the TMF 401
  ``MissingToken`` (the deployed behaviour), so the contract's 401 path is
  exercised for the missing-token case; tampered/expired/wrong-audience
  tokens are unreachable here by design (the token content is not verified)
  — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (the M2M caller for the
  seam legs, the customerProjectManager for the F-01 read-gate legs);
- **no default bearer is injected** (the product-ordering-harness convention):
  Schemathesis's generated cases carry no credentials, so they exercise the
  deployed **401 ``MissingToken``** path for every operation (the contract's
  negative-auth conformance + the TMF ``Error`` shape). The authenticated 2xx
  paths are pinned by the explicit shape tests, which send
  ``Authorization: Bearer contract-token`` through :func:`call`. Injecting a
  default bearer instead would defeat Schemathesis's negative checks
  (ST201/ST203 "missing required Authorization header") — they would see 200
  where the deployed API answers 401;
- the policy client is a **scriptable** fake (``set_policy``): ``ALLOW`` by
  default; ``set_policy(mode="seeded")`` models the identity-access Cedar
  seed (integrationEngineer/admin → ALLOW on all four hub actions;
  customerProjectManager → denied on every hub action, reads included —
  F-01); ``mode="deny"`` → 403 and ``mode="unavailable"`` → 503 fail closed;
- DSQL is the service's in-memory fake
  (``services/integration-hub/tests/fakedb.py``, loaded under a unique
  module name so it cannot collide with the other harnesses' ``fakedb``);
- the DynamoDB tables (correlation, rate-limit, idempotency) and the S3
  OpenAPI bucket are moto-backed, created by the contract test module's
  module-scoped fixture via :func:`install_aws`;
- Secrets Manager is an in-memory fake (``secrets()``);
- the SSRF resolver resolves every test host to one public address
  (:func:`set_resolver` swaps it for the security suite's scripted hosts);
- the caller-delivery poster is an in-memory recorder (``poster()``).

``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at import (a shared
global other modules read — the CPQ-harness rule); each test module sets /
restores it around its own runs via :func:`idempotency_table_env`.
"""

from __future__ import annotations

import contextlib
import http
import importlib.util
import io
import os
import socket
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
sys.path.insert(0, str(ROOT / "services" / "integration-hub" / "src"))

# Environment the handlers read at import — set BEFORE importing
# integration_hub.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-inventory-sync-m2m")
os.environ.setdefault("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "client-inventory-sync-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-integration-hub-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-integration-hub-contract")

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "integration-hub" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "integration_hub_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from integration_hub import deps, router
from integration_hub.config import HubConfig

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table names the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-ih-contract"
CORRELATION_TABLE = "galaxy-hub-callback-correlation-ih-contract"
RATE_LIMIT_TABLE = "galaxy-hub-rate-limit-ih-contract"
OPENAPI_BUCKET = "galaxy-dev-integration-hub-openapi-ih-contract"

REGION = "us-east-2"
ACCOUNT = "123456789012"

#: The verified integration-engineer caller every contract request runs as by
#: default (JWT is injected, not verified — see module docstring).
INTEGRATION_ENGINEER_CALLER = Caller(
    kind="user", subject="engineer-contract-sub", roles=("integrationEngineer",)
)

#: An M2M caller component (the seam's hub_caller-gated caller).
M2M_CALLER = Caller(kind="client", subject="client-inventory-sync-m2m", roles=())

#: A user holding only the customer-project-manager role (F-01: denied every
#: hub action, reads included).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: The platform admin (inherits every hub action in the Cedar seed).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: The public address the default resolver returns for every test host.
PUBLIC_IP = "93.184.216.34"


def public_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
    """Every test host resolves to one public address."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(mode="deny")`` → ``EXPLICIT_DENY`` (→ 403);
    ``set_policy(mode="unavailable")`` → raises (→ 503 fail closed);
    ``set_policy(mode="seeded")`` models the identity-access Cedar seed
    (task 7.1): ``integrationEngineer``/``admin`` → ALLOW on the four hub
    actions; ``customerProjectManager`` → denied on every hub action —
    **reads included** (F-01); ``set_policy(mode="allow")`` restores the
    default.
    """

    #: The hub Cedar actions: the four delivered (design D11) plus the three
    #: capability-routing actions (add-capability-registry, design §10.2:
    #: ``manageCapabilityRouting``/``viewCapabilityRouting`` for
    #: integrationEngineer User only and ``resolveCapability`` for
    #: integrationEngineer User plus the named orchestration M2M Client).
    HUB_ACTIONS = frozenset(
        {
            "manageIntegrationSystem",
            "manageMapping",
            "viewIntegrationSystem",
            "viewMapping",
            "manageCapabilityRouting",
            "viewCapabilityRouting",
            "resolveCapability",
        }
    )

    def __init__(self) -> None:
        self.mode = "allow"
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
        if self.mode == "unavailable":
            raise RuntimeError("VP unavailable")
        if self.mode == "deny":
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        if self.mode == "seeded":
            # The seeded grants: only integrationEngineer/admin hold the hub
            # actions; the customerProjectManager holds none of them (F-01).
            roles = set(_principal_roles(entities))
            action_name = str(action.get("actionId", ""))
            if action_name in self.HUB_ACTIONS and roles & {
                "integrationEngineer",
                "admin",
            }:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        return IsAuthorizedResult(decision="ALLOW")


def _principal_roles(entities: list[dict[str, Any]] | None) -> list[str]:
    """The role attribute of the inline principal entity (user callers).

    The Cedar value shape ``galaxy_common.policy.authorize`` builds:
    ``attributes.roles = {"set": [{"string": role}, …]}``.
    """
    for entity in entities or []:
        identifier = entity.get("identifier") or {}
        if identifier.get("entityType") != "User":
            continue
        attributes = entity.get("attributes") or {}
        roles = attributes.get("roles")
        if isinstance(roles, dict):
            members = roles.get("set") or []
            return [str(member.get("string")) for member in members]
        if isinstance(roles, list):
            return [str(role) for role in roles]
        if isinstance(roles, str):
            return [roles]
    return []


class FakeSecrets:
    """An in-memory Secrets Manager client (values never logged)."""

    def __init__(self, secrets: dict[str, str] | None = None) -> None:
        self.secrets = secrets or {}
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        self.calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {
                    "Error": {
                        "Code": "ResourceNotFoundException",
                        "Message": "not found",
                    }
                },
                "GetSecretValue",
            )
        return {"SecretString": self.secrets[SecretId]}


class PosterRecorder:
    """Records the signed completion POSTs (the delivery fast path)."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        self.posts.append((url, body, headers))
        return 200, b"{}"


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_secrets: FakeSecrets | None = None
_poster: PosterRecorder | None = None
_caller: Caller = INTEGRATION_ENGINEER_CALLER
#: The AWS seams installed by :func:`install_aws` (re-applied on reset).
_aws: dict[str, Any] = {}


def install_aws() -> None:
    """Create the moto-backed AWS data planes and wire them into the seams.

    Must be called **inside** the test module's ``mock_aws()`` context (the
    contract/security modules wrap the whole module in one). Creates the
    correlation + rate-limit + idempotency DynamoDB tables and the S3
    OpenAPI bucket, and sets the corresponding ``deps`` seams.
    """
    import boto3

    ddb = boto3.resource("dynamodb", region_name=REGION)
    corr = ddb.create_table(
        TableName=CORRELATION_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    rate = ddb.create_table(
        TableName=RATE_LIMIT_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=IDEMPOTENCY_TABLE,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    boto3.client("s3", region_name=REGION).create_bucket(
        Bucket=OPENAPI_BUCKET,
        CreateBucketConfiguration={"LocationConstraint": REGION},
    )
    _aws.update(
        {
            "correlation": corr,
            "rate_limit": rate,
            "s3": boto3.client("s3", region_name=REGION),
        }
    )
    deps.set_correlation_table(corr)
    deps.set_rate_limit_table(rate)
    deps.set_s3_client(_aws["s3"])


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy, secrets and poster into the seams."""
    global _conn, _policy, _secrets, _poster, _caller
    _conn = _fakedb.FakeDSQL()
    _policy = _ScriptedPolicyClient()
    _secrets = FakeSecrets()
    _poster = PosterRecorder()
    _caller = INTEGRATION_ENGINEER_CALLER
    deps.set_provider(_fakedb.FakeProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_secrets_client(_secrets)
    deps.set_poster(_poster)
    deps.set_resolver(public_resolver)
    deps.set_config(
        HubConfig(
            correlation_table=CORRELATION_TABLE,
            rate_limit_table=RATE_LIMIT_TABLE,
            openapi_bucket=OPENAPI_BUCKET,
            aws_region=REGION,
            aws_account_id=ACCOUNT,
        )
    )
    # Re-apply the AWS seams when install_aws() already ran (reset_harness
    # drops every seam via deps.reset()).
    if _aws:
        deps.set_correlation_table(_aws["correlation"])
        deps.set_rate_limit_table(_aws["rate_limit"])
        deps.set_s3_client(_aws["s3"])


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh DSQL, policy, secrets, poster) so
    every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    systems, mappings, idempotency records) leak into the next operation's
    generated cases and the suite's result depends on the run order.
    """
    _install_fakes()


def set_policy(mode: str = "allow") -> None:
    """Script the policy fake's decisions (the 403/503/F-01 legs).

    ``mode="deny"`` → every decision is an explicit deny (→ TMF 403);
    ``mode="unavailable"`` → the policy service raises (→ TMF 503 fail
    closed); ``mode="seeded"`` → the identity-access Cedar seed (F-01: the
    customerProjectManager is denied every hub action, reads included);
    ``mode="allow"`` → the default ALLOW. ``reset_harness()`` restores it.
    """
    assert _policy is not None
    _policy.mode = mode


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the M2M / PM legs)."""
    global _caller
    _caller = caller


def set_secrets(secrets: dict[str, str]) -> None:
    """Replace the in-memory Secrets Manager contents."""
    assert _secrets is not None
    _secrets.secrets = dict(secrets)


def set_resolver(resolver: Any) -> None:
    """Swap the SSRF resolver seam (the security suite's scripted hosts)."""
    deps.set_resolver(resolver)


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def secrets_client() -> FakeSecrets:
    """The in-memory Secrets Manager fake (its ``calls`` list is asserted)."""
    assert _secrets is not None
    return _secrets


def poster() -> PosterRecorder:
    """The caller-delivery poster recorder."""
    assert _poster is not None
    return _poster


def dsql() -> Any:
    """The current in-memory DSQL connection (seed + state assertions)."""
    assert _conn is not None
    return _conn


# --------------------------------------------------------------------------
# Seed helpers (the hub's registry/caller/mapping rows, direct DSQL seeding)
# --------------------------------------------------------------------------


def seed_system(
    db: Any,
    *,
    system_id: str = "cosmos",
    base_url: str = "https://cosmos-sim.test",
    operations: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Seed a live registry row directly (test setup)."""
    row: dict[str, Any] = {
        "id": system_id,
        "name": "Cosmos",
        "description": None,
        "kind": "fulfillment",
        "mode": "simulator",
        "base_url": base_url,
        "auth": {"type": "none"},
        "callback": {"mode": "webhook", "verification": "hmac-sha256"},
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rate_limit": {"requestsPerSecond": 10, "burst": 20},
        "operations": operations
        if operations is not None
        else [
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
        "health": {"path": "/health", "intervalMinutes": 5},
        "queue": None,
    }
    row.update(overrides)
    db.seed("hub_system", row)
    return row


def seed_caller(
    db: Any,
    *,
    component: str = "inventory-sync",
    client_id: str = "client-inventory-sync-m2m",
    mode: str = "http",
    callback_url: str | None = "https://inventory-sync.test/callbacks/inventory-sync",
    receiver_secret_arn: str | None = "galaxy/dev/inventory-sync/callback-hmac",
) -> dict[str, Any]:
    """Seed a ``hub_caller`` row (the seam's caller gate)."""
    row: dict[str, Any] = {
        "component": component,
        "client_id": client_id,
        "mode": mode,
        "callback_url": callback_url,
        "receiver_secret_arn": receiver_secret_arn,
        "function_arn": None,
        "enabled": True,
    }
    db.seed("hub_caller", row)
    return row


def seed_mapping(
    db: Any,
    *,
    mapping_id: str,
    system_id: str = "cosmos",
    direction: str = "request",
    status: str = "active",
    expression: str = "$",
    version: int = 1,
) -> None:
    """Seed a mapping row directly (test setup)."""
    db.seed(
        "hub_mapping",
        {
            "id": mapping_id,
            "version": version,
            "system_id": system_id,
            "direction": direction,
            "status": status,
            "expression": expression,
            "description": None,
            "created_by": "tester",
        },
    )


# --------------------------------------------------------------------------
# Env scoping (the shared-global rules)
# --------------------------------------------------------------------------


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the hub table for the duration of
    the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the hub suite must not leak its table name into
    the other modules' runs (the CPQ-harness rule).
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
    """Make the integration-hub caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a hub test can run while another component's fake (the
    product-ordering/identity/CPQ harnesses) is active, and the injected
    principal would be wrong. This context manager re-applies the hub
    injection for the wrapped block and restores the previous
    ``authenticate`` afterwards, so the suite neither depends on import order
    nor leaks its fake into the other modules' runs (the m-0200 lesson; the
    CPQ-harness ``admin_caller()`` pattern).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous_handler = handler_module.authenticate
    previous_auth = auth_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous_handler  # type: ignore[attr-defined]
        auth_module.authenticate = previous_auth  # type: ignore[attr-defined]


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    **Both binding sites are replaced:** the ``tmf_handler`` factory resolves
    ``galaxy_common.handler.authenticate`` at call time, but the hub's custom
    ``content_handler`` re-imports ``galaxy_common.auth.authenticate`` inside
    the function (router.py — the content route is not a ``tmf_handler``), so
    the fake is installed on both modules; the real one would attempt a JWKS
    fetch over the network.

    It still mirrors the deployed behaviour for a **missing or empty** bearer
    token: no ``Authorization: Bearer …`` header (or an empty token) raises
    the TMF 401 ``MissingToken`` (so the contract's 401 path and Schemathesis's
    negative-auth checks see the deployed behaviour). The token's *content* is
    not verified here — signature/expiry/audience validation is proven in
    py-common's unit suites.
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
        # The deployed API verifies the bearer against the Cognito JWKS and
        # answers a malformed token with 401 ``InvalidToken``. The harness does
        # not verify the signature (that is proven in py-common's unit suites),
        # but it **does** mirror the shape gate: a token that is not a JWT
        # (three non-empty ``.``-separated base64url segments) is rejected
        # 401 ``InvalidToken``. This keeps Schemathesis's generated *garbage*
        # bearer tokens (its ignored_auth negatives) on the deployed 401 path
        # instead of letting them reach the business logic — the deployed API
        # would reject them long before a handler ran.
        if not _looks_like_jwt(token.strip()):
            raise _TmfApiError(_TmfErrorKind.AUTHENTICATION, reason="InvalidToken")
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]
    auth_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


#: A JWT-shaped bearer token the harness accepts (three non-empty
#: ``.``-separated segments). The explicit shape tests send this; the token's
#: signature is not verified (the harness injects the configured caller).
TEST_TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0LXN1YiIsInJvbGVzIjpbXX0.signature"


def _looks_like_jwt(token: str) -> bool:
    """True when the token has a JWT's shape: three non-empty ``.``-separated
    base64url segments (header.payload.signature)."""
    parts = token.split(".")
    return len(parts) == 3 and all(part for part in parts)


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "integration-hub.yaml"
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
    # NOTE: no default bearer is injected here (the product_ordering-harness
    # convention). Schemathesis's generated cases carry no credentials, so they
    # exercise the deployed **401 MissingToken** path for every operation (the
    # contract's negative-auth conformance + the TMF ``Error`` shape); the
    # authenticated 2xx paths are pinned by the explicit shape tests, which send
    # ``Authorization: Bearer contract-token`` through :func:`call`. Injecting a
    # default bearer instead would defeat Schemathesis's negative checks
    # (ST201/ST203 "missing required Authorization header") — they would see 200
    # where the deployed API answers 401.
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
                import base64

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

    ``path`` may carry a query string (``/integrationSystem?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": ""}`` to
    send an empty bearer and exercise the 401 path.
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
