"""AgentCore Runtime HTTP wrapper for galaxy-sample-agent.

Implements the Amazon Bedrock AgentCore Runtime container HTTP contract on port
8080: ``POST /invocations`` (delegating to the injected runtime handler) and
``GET /ping`` (``{"status": "Healthy"}`` with HTTP 200, the AWS AgentCore HTTP
protocol contract value).

Design references: design.md › Runtime HTTP contract, › Error model, › Handlers
and modules; threat-model S-1 / D-7; build-stage verification item VI-2.

VI-2: the AgentCore Python SDK app wrapper (``bedrock-agentcore``) is not part
of the locked ``agent_runtime`` dependency set, so this module takes the
documented fallback: a plain FastAPI/uvicorn ASGI app implementing exactly the
two container routes. ``BACKEND``, ``FASTAPI_VERSION`` and ``UVICORN_VERSION``
record the installed stack the fallback runs on.

Handler contract: a handler is a synchronous callable receiving an
``InvocationRequest`` and returning the JSON response body to emit. A returned
body with ``status`` in ``ok``/``confirmation_required``/``refused`` is served
as HTTP 200 with the envelope's ``correlationId`` set from the request; a
returned body with ``status == "configuration_error"`` (build it with
``configuration_error_body``) is served as HTTP 500. Raising
``InvalidRequestError`` yields HTTP 400 and raising ``UnauthorizedError``
yields HTTP 401 with no detail beyond the error code. Every response echoes
``X-Correlation-Id``. Any other exception escaping the handler is contained:
the app logs the correlation id and returns a JSON 500 ``configuration_error``
body with the ``InternalError`` code, never the framework's plain-text 500 and
never without the correlation header.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, cast

import uvicorn
from aws_lambda_powertools import Logger
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

_logger = Logger(service="sample-agent")

SERVICE_HOST: Final[str] = "0.0.0.0"
SERVICE_PORT: Final[int] = 8080

BACKEND: Final[str] = "fastapi-fallback"
FASTAPI_VERSION: Final[str] = importlib.metadata.version("fastapi")
UVICORN_VERSION: Final[str] = importlib.metadata.version("uvicorn")

PING_RESPONSE: Final[Mapping[str, str]] = {"status": "Healthy"}
CORRELATION_HEADER: Final[str] = "X-Correlation-Id"
# AgentCore Runtime sends the execution session id on this header.
SESSION_HEADER: Final[str] = "x-amzn-bedrock-agentcore-runtime-session-id"
_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

TURN_STATUSES: Final[frozenset[str]] = frozenset(
    {"ok", "confirmation_required", "refused"}
)
CONFIGURATION_ERROR_STATUS: Final[str] = "configuration_error"

#: Contained 500 code for an unexpected handler escape (F2).
INTERNAL_ERROR_CODE: Final[str] = "InternalError"
#: Agent name used when ``GALAXY_AGENT_NAME`` is unset.
DEFAULT_AGENT_NAME: Final[str] = "sample-agent"


@dataclass(frozen=True, slots=True)
class InvocationRequest:
    """HTTP-level view of one ``POST /invocations`` request for the handler.

    ``payload`` is the syntactically parsed JSON object; field validation of
    the request envelope is the handler's responsibility. ``headers`` are keyed
    by lower-case header name. ``correlation_id`` is the validated
    ``X-Correlation-Id`` or a fresh UUIDv4, and is always echoed.
    """

    payload: Mapping[str, Any]
    headers: Mapping[str, str]
    correlation_id: str
    session_id: str | None


Handler = Callable[[InvocationRequest], Mapping[str, Any]]


class InvalidRequestError(Exception):
    """Handler outcome mapped to HTTP 400 (design › Error model).

    The error body carries only ``code`` and (when given) ``message`` — never
    values echoed from the request.
    """

    def __init__(
        self, message: str | None = None, *, code: str = "InvalidRequest"
    ) -> None:
        super().__init__(code)
        self.code: str = code
        self.message: str | None = message


class UnauthorizedError(Exception):
    """Handler outcome mapped to HTTP 401 with no detail beyond the code."""


def configuration_error_body(
    *,
    code: str,
    agent: str,
    profile: str | None = None,
    secret_reference: str | None = None,
) -> dict[str, Any]:
    """Build the HTTP 500 ``configuration_error`` body (design › Error model).

    The message names the agent, the profile when known and — for secret
    failures — only the secret reference identifier. It never carries a
    credential value, provider URL or stack trace.
    """
    message = f"agent {agent}: {code}"
    details: list[str] = []
    if profile is not None:
        details.append(f"profile {profile}")
    if secret_reference is not None:
        details.append(f"secret reference {secret_reference}")
    if details:
        message += " (" + ", ".join(details) + ")"
    return {
        "status": CONFIGURATION_ERROR_STATUS,
        "error": {"code": code, "message": message},
    }


def _request_headers(request: Request) -> dict[str, str]:
    return {name.lower(): value for name, value in request.headers.items()}


def _resolve_correlation_id(headers: Mapping[str, str]) -> str:
    candidate = headers.get("x-correlation-id")
    if candidate is not None and _CORRELATION_ID_RE.fullmatch(candidate):
        return candidate
    return str(uuid.uuid4())


def _response_headers(correlation_id: str) -> dict[str, str]:
    return {CORRELATION_HEADER: correlation_id}


async def _parse_json_object(request: Request) -> Mapping[str, Any]:
    try:
        raw = await request.json()
    except ValueError as error:
        raise InvalidRequestError("request body must be valid JSON") from error
    if not isinstance(raw, dict):
        raise InvalidRequestError("request body must be a JSON object")
    return cast("Mapping[str, Any]", raw)


def _invalid_request_response(
    error: InvalidRequestError, correlation_id: str
) -> JSONResponse:
    payload: dict[str, Any] = {"code": error.code}
    if error.message is not None:
        payload["message"] = error.message
    return JSONResponse(
        status_code=400,
        content={"error": payload},
        headers=_response_headers(correlation_id),
    )


def _configuration_error_response(
    body: Mapping[str, Any], correlation_id: str
) -> JSONResponse:
    error = body.get("error")
    if not isinstance(error, Mapping):
        raise TypeError("configuration_error body must carry an error object")
    code = error.get("code")
    message = error.get("message")
    if not isinstance(code, str) or not isinstance(message, str):
        raise TypeError("configuration_error error must carry code and message")
    content: dict[str, Any] = {
        "status": CONFIGURATION_ERROR_STATUS,
        "error": {"code": code, "message": message},
    }
    return JSONResponse(
        status_code=500,
        content=content,
        headers=_response_headers(correlation_id),
    )


def _agent_name() -> str:
    configured = os.environ.get("GALAXY_AGENT_NAME", "").strip()
    return configured if configured else DEFAULT_AGENT_NAME


def _internal_error_response(correlation_id: str) -> JSONResponse:
    """The contained HTTP 500 body for an unexpected handler escape.

    Carries only the fixed ``InternalError`` code and a message naming the
    agent; no exception text, stack trace or address leaves the app, and
    ``X-Correlation-Id`` is always echoed.
    """
    content: dict[str, Any] = {
        "status": CONFIGURATION_ERROR_STATUS,
        "error": {
            "code": INTERNAL_ERROR_CODE,
            "message": f"agent {_agent_name()}: the request could not be processed",
        },
    }
    return JSONResponse(
        status_code=500,
        content=content,
        headers=_response_headers(correlation_id),
    )


async def _invoke_handler(
    handler: Handler,
    request: Request,
    headers: Mapping[str, str],
    correlation_id: str,
) -> Response:
    """Parse the request and map one handler outcome to an HTTP response."""
    try:
        payload = await _parse_json_object(request)
    except InvalidRequestError as error:
        return _invalid_request_response(error, correlation_id)

    invocation = InvocationRequest(
        payload=payload,
        headers=headers,
        correlation_id=correlation_id,
        session_id=headers.get(SESSION_HEADER),
    )
    try:
        body = await run_in_threadpool(handler, invocation)
    except InvalidRequestError as error:
        return _invalid_request_response(error, correlation_id)
    except UnauthorizedError:
        return JSONResponse(
            status_code=401,
            content={"error": {"code": "Unauthorized"}},
            headers=_response_headers(correlation_id),
        )

    status = body.get("status")
    if status in TURN_STATUSES:
        return JSONResponse(
            status_code=200,
            content={**body, "correlationId": correlation_id},
            headers=_response_headers(correlation_id),
        )
    if status == CONFIGURATION_ERROR_STATUS:
        return _configuration_error_response(body, correlation_id)
    raise ValueError(f"unsupported handler status: {status!r}")


def create_app(handler: Handler) -> FastAPI:
    """Build the AgentCore Runtime HTTP app around the injected handler."""
    application = FastAPI(
        title="galaxy-sample-agent",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @application.get("/ping")
    async def ping(request: Request) -> Response:
        correlation_id = _resolve_correlation_id(_request_headers(request))
        return JSONResponse(
            status_code=200,
            content=PING_RESPONSE,
            headers=_response_headers(correlation_id),
        )

    @application.post("/invocations")
    async def invocations(request: Request) -> Response:
        headers = _request_headers(request)
        correlation_id = _resolve_correlation_id(headers)
        try:
            return await _invoke_handler(handler, request, headers, correlation_id)
        except Exception as error:  # noqa: BLE001 — contained 500 on every escape
            _logger.error(
                "unhandled_runtime_error",
                extra={
                    "correlation_id": correlation_id,
                    "error_type": type(error).__name__,
                },
            )
            return _internal_error_response(correlation_id)

    return application


def _default_handler() -> Handler:
    """Resolve ``entrypoint.handle_request`` (wired by task 4.2)."""
    module = importlib.import_module("galaxy_sample_agent.runtime.entrypoint")
    return cast("Handler", vars(module)["handle_request"])


def run(
    *,
    host: str = SERVICE_HOST,
    port: int = SERVICE_PORT,
    handler: Handler | None = None,
) -> None:
    """Serve the AgentCore Runtime HTTP app on ``0.0.0.0:8080``."""
    application = create_app(handler if handler is not None else _default_handler())
    uvicorn.run(application, host=host, port=port)


if __name__ == "__main__":
    run()
