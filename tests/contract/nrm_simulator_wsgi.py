"""WSGI adapter that serves the NRM-simulator Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``nrm_simulator.router.handler`` and translates the proxy result back
into a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/simulators/nrm.yaml`` without AWS or a running
server (the ``inventory_sim_wsgi.py`` pattern).

The harness runs a *healthy admin* configuration:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and the simulator's ``test_api.py``). The fake still answers a **missing**
  bearer token with the TMF 401 ``MissingToken`` (the deployed behaviour), so
  the control API's 401 path is exercised for the missing-token case;
  tampered/expired/wrong-audience tokens are unreachable here by design —
  they are covered by the unit suites. :func:`set_caller` switches the
  injected principal (the non-admin caller for the 403 leg);
- the run-state store is the **real** :class:`NrmSimulatorStore` over a
  moto-backed DynamoDB created by the contract test module's module-scoped
  fixture (``nrm-simulator-state-contract``);
- the seeded config carries ``latencyMs: 0`` (the harness must not sleep the
  suite's wall clock — the contract does not pin the latency value; the
  scenario's *effective* defaults are still applied on a scenario switch);
- the Secrets Manager seam is a fake holding the API key and the registry
  entry's callback secret (never the receiver secret — TM-IS-01); the API key
  value is known to the harness so the explicit tests can drive the data
  endpoints (generated Schemathesis traffic deliberately does NOT carry it —
  the 401 path is what generated cases exercise);
- the SSRF guard's DNS seam (``socket.getaddrinfo``) resolves every hostname
  to a public address — the guard's range checks still run on the answer (the
  CPQ/inventory-sim harness precedent);
- the signed-callback sender is replaced by a recorder (no real HTTP from the
  contract suite);
- the seeded default config (``happy``, no callbackUrl) keeps the apply path
  off the network: no callback send, no scenario sleep beyond the configured
  latency (which the harness seeds at 0).
"""

from __future__ import annotations

import base64
import contextlib
import http
import io
import os
import socket
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the simulator source importable without `uv sync` in the simulator
# (same convention as the other contract harnesses).
sys.path.insert(0, str(ROOT / "simulators" / "nrm" / "src"))

# Environment the handlers read at import — set BEFORE importing
# nrm_simulator.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-nrm-sim-contract",
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-nrm-sim-contract/.well-known/jwks.json",
)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-nrm-sim-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-nrm-sim-contract")

from galaxy_common import auth as auth_module  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from nrm_simulator import callback as sim_callback  # noqa: E402
from nrm_simulator import deps, router  # noqa: E402
from nrm_simulator.seed import DEFAULT_CONFIG  # noqa: E402
from nrm_simulator.store import NrmSimulatorStore  # noqa: E402

#: The REAL signed-callback sender, saved before the harness's recorder
#: replaces the module attribute (the security suite tests the send-time
#: guard behaviour on it).
real_send_signed_callback = sim_callback.send_signed_callback

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates.
STATE_TABLE = "nrm-simulator-state-contract"

#: The harness's fake API key (the data endpoints' ``X-Api-Key``). Generated
#: Schemathesis traffic deliberately does NOT carry it (the 401 path); the
#: explicit tests do. A ``test-``-prefixed placeholder (the source secret
#: scan excludes placeholder values) — never a real credential.
API_KEY = "test-nrm-sim-api-key"

#: The registry entry's callback secret (hub-managed namespace) — the
#: simulator's role reads this, never the receiver secret (TM-IS-01).
REGISTRY_CALLBACK_SECRET = "test-nrm-sim-registry-callback-secret"

#: The verified admin caller every control-API request runs as (JWT is
#: injected, not verified — see module docstring).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: A user holding only the order-operations role (denied the control API).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)


class _FakeSecrets:
    """The fake Secrets Manager client: the API key and the registry entry's
    callback secret (never the receiver secret — TM-IS-01)."""

    def __init__(self) -> None:
        self.values = {
            "galaxy/dev/nrm-simulator/api-key": API_KEY,
            "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac": (
                REGISTRY_CALLBACK_SECRET
            ),
        }
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        value = self.values.get(SecretId)
        if value is None:
            raise KeyError(SecretId)
        return {"SecretString": value}


class _CallbackRecorder:
    """Records the signed-callback sends (no real HTTP from the suite)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, *, callback_url: str, payload: dict[str, Any], **_: Any) -> bool:
        self.sent.append({"callback_url": callback_url, "payload": payload})
        return True


def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
    """The SSRF guard's DNS seam: every hostname resolves to a public address.

    The guard's range checks still run on the answer (a public address passes);
    no real DNS is performed by the contract suite (the CPQ-harness precedent).
    """
    return [(2, 1, 6, "", ("93.184.216.34", port or 443))]


# Module-level harness state (recreated by :func:`reset_harness`).
_store: NrmSimulatorStore | None = None
_secrets: _FakeSecrets | None = None
_callback_recorder: _CallbackRecorder | None = None
_caller: Caller = ADMIN_CALLER


def _install_fakes() -> None:
    """Wire the fakes into every ``deps.py`` seam, the DNS seam and the
    callback sender."""
    global _store, _secrets, _callback_recorder, _caller
    deps.reset()
    router.reset_api_key_cache()
    _store = NrmSimulatorStore(STATE_TABLE)
    _secrets = _FakeSecrets()
    _callback_recorder = _CallbackRecorder()
    _caller = ADMIN_CALLER
    deps.set_store(_store)
    deps.set_secrets(_secrets)
    # The SSRF guard resolves through socket.getaddrinfo by default.
    socket.getaddrinfo = _fake_getaddrinfo  # type: ignore[assignment]
    # The signed-callback sender records instead of posting (no real HTTP).
    sim_callback.send_signed_callback = _callback_recorder  # type: ignore[assignment]


def reset_harness() -> None:
    """Recreate the stateful fakes and restore the seeded run state so every
    contract test starts from a clean simulator.

    Per-operation isolation: without this, one operation's writes (applied
    charges, config changes, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on the run
    order. The moto-backed table must already exist (the test module's fixture
    creates it); this function only writes through the store.

    The seeded config carries ``latencyMs: 0`` so the suite does not sleep the
    wall clock (the contract does not pin the latency value; a scenario switch
    still applies the scenario's effective defaults).
    """
    _install_fakes()
    assert _store is not None
    _store.delete_all()
    _store.put_config_if_absent({**DEFAULT_CONFIG, "latencyMs": 0})
    router._seed_accounts(_store)


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the non-admin 403 leg)."""
    global _caller
    _caller = caller


def callback_sends() -> list[dict[str, Any]]:
    """The signed-callback sends the recorder collected."""
    assert _callback_recorder is not None
    return _callback_recorder.sent


def secrets_fake() -> _FakeSecrets:
    """The fake Secrets Manager client (the secret-split assertions)."""
    assert _secrets is not None
    return _secrets


def store() -> NrmSimulatorStore:
    """The current run-state store (row-level assertions)."""
    assert _store is not None
    return _store


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the NRM-simulator caller injection the active one for the block
    (the product-ordering-harness pattern — the last-imported harness wins
    process-wide, so the suite re-applies its own injection and restores the
    previous one afterwards)."""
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
    signature/expiry/audience validation is proven in the unit suites.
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "simulators" / "nrm.yaml"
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


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
    api_key: str | None = API_KEY,
) -> tuple[int, dict[str, str], Any]:
    """Invoke the harness app directly and return ``(status, headers, body)``.

    ``path`` may carry a query string. ``json_body`` is serialized to JSON;
    ``raw_body`` sends a literal body. The default headers carry a bearer
    token (the harness injects the admin caller); pass
    ``headers={"Authorization": None}`` to send no bearer and exercise the
    401 path. ``api_key`` adds the data endpoints' ``X-Api-Key`` (None omits
    it — the 401 path).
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
    all_headers: dict[str, str | None] = {
        "Authorization": "Bearer contract-token",
        "X-Api-Key": api_key,
    }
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
    return status, response_headers, parsed
