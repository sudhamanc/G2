"""WSGI adapter that serves the health Lambda handler over HTTP.

Translates a WSGI request into an API Gateway (REST) proxy event, invokes
``galaxy_health.handler.handler`` and translates the proxy result back into
a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/health.yaml`` without AWS or a running server.

The harness always runs a *healthy* configuration (``BUILD_VERSION`` set,
``HEALTH_FORCE_FAIL`` unset), matching a deployed baseline: the contract's
500 path is unreachable here by design (see README.md).
"""

import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from galaxy_health.handler import handler

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

# Healthy deployed configuration: BUILD_VERSION is injected at synth time and
# HEALTH_FORCE_FAIL is never set by the stack (threat model TM-02).
os.environ.setdefault("BUILD_VERSION", "contract-test")
os.environ.pop("HEALTH_FORCE_FAIL", None)

_STATUS_PHRASES = {200: "200 OK", 500: "500 Internal Server Error"}

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = (
    Path(__file__).resolve().parents[2] / "contracts" / "openapi" / "health.yaml"
)
_SPEC_BODY = _SPEC_PATH.read_bytes()


def _proxy_event(environ: WSGIEnvironment) -> dict[str, Any]:
    """Build an API Gateway proxy event from the WSGI environment.

    The handler reads no request data (threat model H4), so the event only
    needs to be shape-correct; it is included for fidelity with the deployed
    Lambda integration.
    """
    headers = {
        key[len("HTTP_") :].replace("_", "-").lower(): value
        for key, value in environ.items()
        if key.startswith("HTTP_")
    }
    if "CONTENT_TYPE" in environ:
        headers["content-type"] = environ["CONTENT_TYPE"]
    return {
        "httpMethod": environ.get("REQUEST_METHOD", "GET"),
        "path": environ.get("PATH_INFO", "/"),
        "headers": headers,
        "queryStringParameters": None,
        "body": None,
    }


def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
    """WSGI entrypoint: invoke the Lambda handler and return its proxy result.

    Also serves the contract document itself at ``/openapi.json`` so
    Schemathesis can load the spec through this app.

    Routing mirrors the deployed edge: the API Gateway HTTP API has exactly
    one route (``GET /health``, asserted in
    ``infra/test/baseline-stack.test.ts``), so any other method or path
    answers 404 — the handler itself is method-agnostic (threat model H4).
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
    if path != "/health" or environ.get("REQUEST_METHOD", "GET") != "GET":
        start_response("404 Not Found", [("content-type", "application/json")])
        return [b'{"message": "Missing Authentication Token"}']
    result = handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    status_line = _STATUS_PHRASES.get(status_code, f"{status_code} Status")
    headers = [
        (str(key).title(), str(value)) for key, value in result["headers"].items()
    ]
    start_response(status_line, headers)
    return [result["body"].encode("utf-8")]
