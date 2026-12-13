"""WSGI adapter that serves the CPQ simulator Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``cpq_simulator.router.handler`` and translates the proxy result back
into a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/simulators/cpq.yaml`` without AWS or a running
server (the ``identity_wsgi.py`` pattern).

The harness always runs a *healthy admin* configuration:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and the simulator's ``test_router_auth.py``). The fake still answers a
  **missing** bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour), so the contract's 401 path is exercised for the missing-token
  case; tampered/expired/wrong-audience tokens are unreachable here by design
  (the token content is not verified) — they are covered by the unit suites
  (``simulators/cpq/tests/test_router_auth.py``);
- the run-state store is a moto-backed DynamoDB created by the contract test
  module's session fixture (``cpq-simulator-state-contract``);
- the idempotency table is a moto-backed DynamoDB created by the same fixture
  (``galaxy-idempotency-cpq-contract``);
- the order-intake target is a fake client that records every call and
  replays ``201 ProductOrder {id: po-1, state: acknowledged}`` by default;
- the M2M token provider, the async-channel clients (SQS / EventBridge) and
  the sleep used for injected latency are fakes;
- the SSRF guard's DNS seam (``socket.getaddrinfo``) resolves every hostname
  to a public address — the guard's range checks still run on the answer.
"""

from __future__ import annotations

import base64
import contextlib
import http
import os
import socket
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the simulator source importable without `uv sync` in the simulator
# (same convention as conftest.py for the service contract harnesses).
sys.path.insert(0, str(ROOT / "simulators" / "cpq" / "src"))

# Environment the handlers read at import — set BEFORE importing cpq_simulator.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-cpq-contract",
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-cpq-contract/.well-known/jwks.json",
)
os.environ.setdefault("CPQ_STATE_TABLE_NAME", "cpq-simulator-state-contract")
# NOTE: IDEMPOTENCY_TABLE_NAME is deliberately NOT set here. It is a shared
# global that other contract modules (identity, product-catalog, …) read to
# clear *their* idempotency table; setting it at import would point them at the
# CPQ table. Each CPQ test module sets/restores it only for its own tests via
# :func:`idempotency_table_env`.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-cpq-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric("HandlerInvocation", ...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-cpq-contract")

from cpq_simulator import deps, seed
from cpq_simulator import router as router_module
from cpq_simulator.router import handler
from cpq_simulator.store import CpqSimulatorStore
from cpq_simulator.target_client import TargetResponse
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table names the contract test module's moto fixture creates.
STATE_TABLE = "cpq-simulator-state-contract"
IDEMPOTENCY_TABLE = "galaxy-idempotency-cpq-contract"

#: The agreement read surface's API key the fake secrets client serves
#: (add-intake-routing-and-agreement). The real key lives only in Secrets
#: Manager (``galaxy/dev/cpq-simulator/api-key``); the harness's fake stands
#: in for that secret so the ``X-Api-Key`` leg is exercisable. The value is
#: an obvious test sentinel — never a real credential.
AGREEMENT_API_KEY = "SENTINEL-CPQ-AGREEMENT-KEY-CONTRACT"
AGREEMENT_BASE = "/tmf-api/agreementManagement/v5"


class FakeSecrets:
    """The Secrets Manager seam: serves the agreement surface's API key
    (the only secret the simulator reads at run time on the contract paths).
    """

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        return {"SecretString": AGREEMENT_API_KEY}


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the CPQ table for the duration.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block and restores the previous value afterwards — the CPQ
    suite must not leak its table name into the other modules' runs.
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
def admin_caller() -> Iterator[None]:
    """Make the CPQ verified-**admin** caller the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate`` with
    its own fake, and the **last-imported** harness wins process-wide — so a CPQ
    test can run while another component's fake (staging a non-admin caller) is
    active, and its admin-gated operations would answer 403. This context
    manager re-applies the CPQ admin-caller injection for the wrapped block and
    restores the previous ``authenticate`` afterwards, so the CPQ suite neither
    depends on import order nor leaks its fake into the other modules' runs.
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_admin_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous


#: The verified admin caller every contract request runs as (JWT is injected,
#: not verified — see module docstring). Same shape as the identity harness's
#: caller, so the two contract suites are interchangeable in one process.
ADMIN_CALLER = Caller(
    kind="user",
    subject="admin-contract-sub",
    roles=("admin",),
    email="admin@example.com",
)

#: The configured order-intake target (a public https base URL; the fake
#: resolver accepts it and the fake target client answers it).
TARGET_URL = "https://order-intake.example.com"


class FakeTargetClient:
    """Records every target call; replays 201 ``ProductOrder po-1`` by default."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def _record(self, kind: str, **kwargs: Any) -> TargetResponse:
        self.calls.append({"kind": kind, **kwargs})
        return TargetResponse(
            201, {"@type": "ProductOrder", "id": "po-1", "state": "acknowledged"}
        )

    def post_product_order(self, base_url: str, **kwargs: Any) -> TargetResponse:
        return self._record("productOrder", base_url=base_url, **kwargs)

    def post_cancel_product_order(self, base_url: str, **kwargs: Any) -> TargetResponse:
        return self._record("cancelProductOrder", base_url=base_url, **kwargs)


class FakeSQS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": f"sqs-msg-{len(self.sent)}"}


class FakeEvents:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def put_events(self, **kwargs: Any) -> dict[str, Any]:
        self.entries.extend(kwargs.get("Entries", []))
        return {"Entries": [{"EventId": f"eb-event-{len(self.entries)}"}]}


def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
    """The SSRF guard's DNS seam: every hostname resolves to a public address.

    The guard's range checks still run on the answer (a public address passes);
    no real DNS is performed by the contract suite.
    """
    return [(2, 1, 6, "", ("93.184.216.34", port or 443))]


def _install_fakes() -> None:
    """Wire the fakes into every ``deps.py`` seam and the DNS/auth edges."""
    deps.reset()
    deps.set_store(CpqSimulatorStore(STATE_TABLE))
    deps.set_target_client(FakeTargetClient())
    deps.set_token_provider(lambda: "SENTINEL-CONTRACT-TOKEN")
    deps.set_sqs(FakeSQS())
    deps.set_events(FakeEvents())
    deps.set_sleep(lambda _seconds: None)
    # The agreement read surface's API key (add-intake-routing-and-agreement):
    # the fake secrets client serves the sentinel key; the router caches it
    # per environment, so the cache is dropped on every reset.
    deps.set_secrets(FakeSecrets())
    router_module.reset_api_key_cache()
    # The SSRF guard resolves through socket.getaddrinfo by default.
    socket.getaddrinfo = _fake_getaddrinfo  # type: ignore[assignment]


def _inject_admin_caller() -> None:
    """Replace JWT verification with a fixed verified admin caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler
    and ``simulators/cpq/tests/test_router_auth.py``).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in the unit suites.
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
        auth_module._current_caller.set(ADMIN_CALLER)
        return ADMIN_CALLER

    auth_module_handler = sys.modules["galaxy_common.handler"]
    auth_module_handler.authenticate = fake_authenticate  # type: ignore[attr-defined]


def reset_harness() -> None:
    """Recreate the stateful fakes so every contract test starts clean.

    Re-seeds the run state (templates, scenarios, default config — restore),
    points the target at the configured base URL (the seeded default is the
    fail-safe ``null``), and resets the target client's recorded calls. Per-
    operation isolation: without this, one operation's writes leak into the
    next operation's generated cases.

    The moto-backed tables must already exist (the test module's fixture
    creates them); this function only writes through the store.
    """
    _install_fakes()
    store = deps.get_store()
    seed.seed_all(store, restore_config=True)
    # The seeded default targetUrl is null (fail-safe); the healthy harness
    # points it at the configured base URL so submissions execute.
    store.put_config({"targetUrl": TARGET_URL})


_install_fakes()
_inject_admin_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "simulators" / "cpq.yaml"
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
    result = handler(_proxy_event(environ), None)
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
