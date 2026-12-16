"""WSGI adapter that serves the email-capture simulator over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``email_capture_simulator.router.handler`` and translates the proxy
result back into a WSGI response (the ``inventory_sim_wsgi.py`` pattern).

The harness runs a **healthy admin** configuration:

- the Secrets Manager seam is a fake returning a **deterministic test key**
  (``API_KEY`` — an obviously fake contract value, never a real secret; the
  real key lives only in Secrets Manager, provisioned by CDK task 8.2). The
  router reads it at run time through the seam and compares in constant time
  (V-7);
- a verified **admin** caller is injected in place of JWT verification for
  the control API (the JWT wiring is proven in py-common's test_auth/
  test_handler). The fake still answers a **missing** bearer token with the
  TMF 401 ``MissingToken`` (the deployed behaviour);
- the in-memory store is reset between tests (the deterministic seed —
  empty inbox, ``happy``, no latency).

The capture API's 2xx paths are pinned by the explicit shape tests (generated
traffic deliberately does NOT carry the harness's key — the same posture as
the inventory simulator's data endpoints); the control API runs under the
injected admin caller.
"""

from __future__ import annotations

import base64
import contextlib
import http
import io
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the simulator source importable without `uv sync` (the other harnesses'
# convention).
sys.path.insert(0, str(ROOT / "simulators" / "email-capture" / "src"))

# Environment the handlers read at import — set BEFORE importing the
# simulator (the per-route tmf_handlers are built at import).
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-email-capture-contract")
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-email-capture-contract"
)

from galaxy_common import auth as auth_module  # noqa: I001
from galaxy_common.auth import Caller

from email_capture_simulator import deps, router
from email_capture_simulator.router import reset_api_key_cache
from email_capture_simulator.store import reset_store

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The deterministic **test** API key (an obviously fake contract value — the
#: real key lives only in Secrets Manager; this is the fake the harness's
#: secrets seam returns, never a shipped secret).
API_KEY = "contract-capture-api-key-not-a-real-secret"

#: The verified admin caller for the control API (JWT is injected, not
#: verified — see module docstring).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: An authenticated caller WITHOUT the admin role (the control-API 403 leg).
NON_ADMIN_CALLER = Caller(kind="user", subject="plain-contract-sub", roles=())


class _FakeSecrets:
    """The Secrets Manager seam fake — returns the deterministic test key for
    the capture API-key secret (and any other secret id)."""

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        return {"SecretString": API_KEY}


_caller: Caller = ADMIN_CALLER


def reset_harness() -> None:
    """Fresh deterministic seed + the fake secrets seam + the admin caller."""
    global _caller
    _caller = ADMIN_CALLER
    reset_store()
    reset_api_key_cache()
    deps.set_secrets(_FakeSecrets())


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the control-API legs)."""
    global _caller
    _caller = caller


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the email-capture caller injection the active one for the block
    (the m-0200 lesson — the last-imported harness wins process-wide)."""
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller (the deployed
    behaviour for a **missing** bearer token — TMF 401 ``MissingToken`` — is
    mirrored; the token's content is not verified here)."""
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


reset_harness()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "simulators" / "email-capture.yaml"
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
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    The default headers carry a bearer token (the harness injects the caller)
    — the control API runs as the injected admin; pass
    ``headers={"Authorization": None}`` for the 401 path. The capture API's
    ``X-Api-Key`` is NOT sent by default (generated/explicit traffic carries
    it explicitly — the 401 path is the default posture, the inventory
    simulator precedent).
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if json_body is not None:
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