"""AgentCore Runtime HTTP wrapper contract tests (task 4.1).

Design refs: design.md › Runtime HTTP contract, › Error model, › Handlers and
modules; threat-model S-1 / D-7; build-stage verification item VI-2.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import logging
import uuid
from types import ModuleType
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

RUNTIME_APP_MODULE = "galaxy_sample_agent.runtime.app"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
CORRELATION_HEADER = "X-Correlation-Id"


def _runtime_app() -> ModuleType:
    return importlib.import_module(RUNTIME_APP_MODULE)


def _envelope(status: str = "ok") -> dict[str, Any]:
    return {
        "agent": "sample-agent",
        "sessionId": "sess-3f7a9c2e1b4d4e8a9c2f5d6e7f8a9b0c",
        "status": status,
        "profile": "fast",
        "answer": "The active product specifications are: ps-2.",
        "confirmation": None,
        "refusal": None,
    }


# --- VI-2: installed backend and container contract facts ------------------


def test_app_wrapper__vi2_backend_pinned_to_installed_stack() -> None:
    runtime_app = _runtime_app()
    sdk_installed = importlib.util.find_spec("bedrock_agentcore") is not None
    if sdk_installed:
        sdk = importlib.import_module("bedrock_agentcore.runtime")
        assert hasattr(sdk, "BedrockAgentCoreApp")
        assert hasattr(sdk.BedrockAgentCoreApp, "entrypoint")
        assert runtime_app.BACKEND == "bedrock-agentcore"
    else:
        # bedrock-agentcore is not in the locked agent_runtime extra, so the
        # documented VI-2 fallback (plain FastAPI/uvicorn ASGI app implementing
        # POST /invocations and GET /ping) is the backend taken.
        assert runtime_app.BACKEND == "fastapi-fallback"
    assert runtime_app.FASTAPI_VERSION == importlib.metadata.version("fastapi")
    assert runtime_app.UVICORN_VERSION == importlib.metadata.version("uvicorn")


def test_app_wrapper__ping_returns_healthy() -> None:
    runtime_app = _runtime_app()
    client = TestClient(runtime_app.create_app(lambda request: {"status": "ok"}))

    response = client.get("/ping")

    assert response.status_code == 200
    assert response.json() == {"status": "Healthy"}


def test_app_wrapper__ping_echoes_the_correlation_header() -> None:
    runtime_app = _runtime_app()
    client = TestClient(runtime_app.create_app(lambda request: {"status": "ok"}))

    echoed = client.get("/ping", headers={CORRELATION_HEADER: "corr-ping-1"})
    assert echoed.headers[CORRELATION_HEADER] == "corr-ping-1"

    generated = client.get("/ping")
    value = generated.headers[CORRELATION_HEADER]
    assert uuid.UUID(value).version == 4


# --- POST /invocations: delegation, correlation and envelope echo ----------


def test_app_wrapper__routes_are_exactly_invocations_and_ping() -> None:
    runtime_app = _runtime_app()
    application = runtime_app.create_app(_envelope_handler)

    routes = {
        (route.path, tuple(sorted(route.methods)))
        for route in application.routes
        if getattr(route, "methods", None)
    }

    assert routes == {("/invocations", ("POST",)), ("/ping", ("GET",))}


def _envelope_handler(request: Any) -> dict[str, Any]:
    return _envelope()


def test_app_wrapper__invocations_delegates_to_the_injected_handler() -> None:
    runtime_app = _runtime_app()
    received: list[Any] = []

    def handler(request: Any) -> dict[str, Any]:
        received.append(request)
        return _envelope()

    client = TestClient(runtime_app.create_app(handler))
    payload = {
        "message": "which product specifications are active?",
        "sessionId": "sess-3f7a9c2e1b4d4e8a9c2f5d6e7f8a9b0c",
    }
    response = client.post(
        "/invocations",
        json=payload,
        headers={
            "Authorization": "Bearer user-access-token",
            CORRELATION_HEADER: "corr-123",
            SESSION_HEADER: "runtime-session-196a9f26b28a4ad9b1c2d3e4f5a6b7c8",
        },
    )

    assert response.status_code == 200
    assert response.headers[CORRELATION_HEADER] == "corr-123"
    assert response.json() == {**_envelope(), "correlationId": "corr-123"}
    assert len(received) == 1
    invocation = received[0]
    assert invocation.payload == payload
    assert invocation.correlation_id == "corr-123"
    assert invocation.session_id == "runtime-session-196a9f26b28a4ad9b1c2d3e4f5a6b7c8"
    assert invocation.headers["authorization"] == "Bearer user-access-token"
    assert invocation.headers["x-correlation-id"] == "corr-123"


@pytest.mark.parametrize("status", ["ok", "confirmation_required", "refused"])
def test_app_wrapper__turn_statuses_map_to_http_200(status: str) -> None:
    runtime_app = _runtime_app()
    client = TestClient(runtime_app.create_app(lambda request: _envelope(status)))

    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-200"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == status
    assert response.json()["correlationId"] == "corr-200"
    assert response.headers[CORRELATION_HEADER] == "corr-200"


def test_app_wrapper__invocations_distrusts_an_invalid_correlation_header() -> None:
    runtime_app = _runtime_app()
    seen: list[str] = []

    def handler(request: Any) -> dict[str, Any]:
        seen.append(request.correlation_id)
        return _envelope()

    client = TestClient(runtime_app.create_app(handler))
    body = {"message": "hi", "sessionId": "sess-1"}

    absent = client.post("/invocations", json=body)
    generated = absent.headers[CORRELATION_HEADER]
    assert uuid.UUID(generated).version == 4
    assert seen[-1] == generated
    assert absent.json()["correlationId"] == generated

    malformed = client.post(
        "/invocations",
        json=body,
        headers={CORRELATION_HEADER: "bad value with spaces"},
    )
    fresh = malformed.headers[CORRELATION_HEADER]
    assert fresh != "bad value with spaces"
    assert uuid.UUID(fresh).version == 4
    assert seen[-1] == fresh

    boundary_valid = "corr:" + "a" * 123
    assert len(boundary_valid) == 128
    accepted = client.post(
        "/invocations",
        json=body,
        headers={CORRELATION_HEADER: boundary_valid},
    )
    assert accepted.headers[CORRELATION_HEADER] == boundary_valid
    assert seen[-1] == boundary_valid

    too_long = "a" * 129
    rejected = client.post(
        "/invocations",
        json=body,
        headers={CORRELATION_HEADER: too_long},
    )
    assert rejected.headers[CORRELATION_HEADER] != too_long
    assert uuid.UUID(rejected.headers[CORRELATION_HEADER]).version == 4
    assert seen[-1] == rejected.headers[CORRELATION_HEADER]


def test_app_wrapper__missing_session_header_is_passed_as_none() -> None:
    runtime_app = _runtime_app()
    received: list[Any] = []

    def handler(request: Any) -> dict[str, Any]:
        received.append(request)
        return _envelope()

    client = TestClient(runtime_app.create_app(handler))
    client.post("/invocations", json={"message": "hi", "sessionId": "sess-1"})

    assert received[0].session_id is None


@pytest.mark.parametrize("raw", [b"{not json", b"[]", b'"text"'])
def test_app_wrapper__malformed_json_body_maps_to_400_without_calling_handler(
    raw: bytes,
) -> None:
    runtime_app = _runtime_app()
    called: list[Any] = []

    def handler(request: Any) -> dict[str, Any]:
        called.append(request)
        return _envelope()

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        content=raw,
        headers={
            "Content-Type": "application/json",
            CORRELATION_HEADER: "corr-bad-body",
        },
    )

    assert response.status_code == 400
    assert response.headers[CORRELATION_HEADER] == "corr-bad-body"
    error = response.json()["error"]
    assert error["code"] == "InvalidRequest"
    assert isinstance(error["message"], str) and error["message"]
    assert "not json" not in str(response.json())
    assert called == []


# --- Error mapping (design › Error model) ----------------------------------


def test_app_wrapper__handler_invalid_request_maps_to_400() -> None:
    runtime_app = _runtime_app()

    def handler(request: Any) -> dict[str, Any]:
        raise runtime_app.InvalidRequestError("message must not be empty")

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        json={"message": "", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-400"},
    )

    assert response.status_code == 400
    assert response.headers[CORRELATION_HEADER] == "corr-400"
    assert response.json() == {
        "error": {"code": "InvalidRequest", "message": "message must not be empty"}
    }


def test_app_wrapper__confirmation_mismatch_is_400_with_code_only() -> None:
    runtime_app = _runtime_app()

    def handler(request: Any) -> dict[str, Any]:
        raise runtime_app.InvalidRequestError(code="ConfirmationMismatch")

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        json={"message": "confirm", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-mismatch"},
    )

    assert response.status_code == 400
    assert response.headers[CORRELATION_HEADER] == "corr-mismatch"
    assert response.json() == {"error": {"code": "ConfirmationMismatch"}}


def test_app_wrapper__unauthorized_maps_to_401_without_detail() -> None:
    runtime_app = _runtime_app()

    def handler(request: Any) -> dict[str, Any]:
        raise runtime_app.UnauthorizedError()

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-401"},
    )

    assert response.status_code == 401
    assert response.headers[CORRELATION_HEADER] == "corr-401"
    assert response.json() == {"error": {"code": "Unauthorized"}}


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    [
        (
            {"code": "AgentNotBound", "agent": "sample-agent"},
            "agent sample-agent: AgentNotBound",
        ),
        (
            {"code": "ProfileDeactivated", "agent": "sample-agent", "profile": "fast"},
            "agent sample-agent: ProfileDeactivated (profile fast)",
        ),
        (
            {
                "code": "SecretReferenceMissing",
                "agent": "sample-agent",
                "profile": "fast",
                "secret_reference": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-anthropic-d4e5f6",
            },
            (
                "agent sample-agent: SecretReferenceMissing (profile fast, "
                "secret reference arn:aws:secretsmanager:us-east-2:123456789012:"
                "secret:galaxy-model-anthropic-d4e5f6)"
            ),
        ),
    ],
    ids=["agent_only", "profile", "secret_reference"],
)
def test_app_wrapper__configuration_error_maps_to_500(
    kwargs: dict[str, Any], expected_message: str
) -> None:
    runtime_app = _runtime_app()

    def handler(request: Any) -> dict[str, Any]:
        return cast("dict[str, Any]", runtime_app.configuration_error_body(**kwargs))

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-500"},
    )

    assert response.status_code == 500
    assert response.headers[CORRELATION_HEADER] == "corr-500"
    assert response.json() == {
        "status": "configuration_error",
        "error": {"code": kwargs["code"], "message": expected_message},
    }


def test_app_wrapper__configuration_error_body_drops_extra_fields() -> None:
    runtime_app = _runtime_app()

    def handler(request: Any) -> dict[str, Any]:
        return {
            "status": "configuration_error",
            "error": {
                "code": "RegistryUnavailable",
                "message": "agent sample-agent: RegistryUnavailable",
                "traceback": "internal detail that must not leave the app",
            },
        }

    client = TestClient(runtime_app.create_app(handler))
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-500-norm"},
    )

    assert response.status_code == 500
    assert response.json() == {
        "status": "configuration_error",
        "error": {
            "code": "RegistryUnavailable",
            "message": "agent sample-agent: RegistryUnavailable",
        },
    }


# --- Module entrypoint: host, port 8080 and default handler wiring ---------


def test_app_wrapper__run_binds_port_8080_on_all_interfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_app = _runtime_app()
    assert runtime_app.SERVICE_HOST == "0.0.0.0"
    assert runtime_app.SERVICE_PORT == 8080

    captured: dict[str, Any] = {}

    def fake_run(application: Any, *, host: str, port: int) -> None:
        captured["application"] = application
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(runtime_app.uvicorn, "run", fake_run)
    runtime_app.run(handler=_envelope_handler)

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8080
    client = TestClient(captured["application"])
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-run"},
    )
    assert response.status_code == 200
    assert response.headers[CORRELATION_HEADER] == "corr-run"


def test_app_wrapper__run_wires_entrypoint_handle_request_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    runtime_app = _runtime_app()
    entrypoint_module = types.ModuleType("galaxy_sample_agent.runtime.entrypoint")

    def handle_request(request: Any) -> dict[str, Any]:
        return {
            **_envelope(),
            "sessionId": request.session_id or "sess-from-body",
            "answer": "handled by entrypoint",
        }

    monkeypatch.setattr(
        entrypoint_module, "handle_request", handle_request, raising=False
    )
    monkeypatch.setitem(
        sys.modules, "galaxy_sample_agent.runtime.entrypoint", entrypoint_module
    )

    captured: dict[str, Any] = {}

    def fake_run(application: Any, *, host: str, port: int) -> None:
        captured["application"] = application
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(runtime_app.uvicorn, "run", fake_run)
    runtime_app.run()

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8080
    client = TestClient(captured["application"])
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={
            CORRELATION_HEADER: "corr-entrypoint",
            SESSION_HEADER: "runtime-session-196a9f26b28a4ad9b1c2d3e4f5a6b7c8",
        },
    )
    assert response.status_code == 200
    assert response.json()["answer"] == "handled by entrypoint"
    assert (
        response.json()["sessionId"]
        == "runtime-session-196a9f26b28a4ad9b1c2d3e4f5a6b7c8"
    )
    assert response.headers[CORRELATION_HEADER] == "corr-entrypoint"


# --- F2: every handler escape is contained with a correlation header -------


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_app_wrapper__unhandled_handler_error_maps_to_contained_500_with_correlation_header() -> (
    None
):
    runtime_app = _runtime_app()
    capture = _LogCapture()
    runtime_app._logger.addHandler(capture)
    try:

        def handler(request: Any) -> dict[str, Any]:
            raise RuntimeError("internal detail that must not leave the app")

        client = TestClient(
            runtime_app.create_app(handler), raise_server_exceptions=False
        )
        response = client.post(
            "/invocations",
            json={"message": "hi", "sessionId": "sess-1"},
            headers={CORRELATION_HEADER: "corr-500-escape"},
        )
    finally:
        runtime_app._logger.removeHandler(capture)

    assert response.status_code == 500
    assert response.headers[CORRELATION_HEADER] == "corr-500-escape"
    assert response.json() == {
        "status": "configuration_error",
        "error": {
            "code": "InternalError",
            "message": "agent sample-agent: the request could not be processed",
        },
    }
    assert "internal detail" not in response.text
    assert "RuntimeError" not in response.text
    assert len(capture.records) == 1
    assert getattr(capture.records[0], "correlation_id", None) == "corr-500-escape"
    assert getattr(capture.records[0], "error_type", None) == "RuntimeError"


def test_app_wrapper__unsupported_handler_status_maps_to_contained_500_with_correlation_header() -> (
    None
):
    runtime_app = _runtime_app()
    client = TestClient(
        runtime_app.create_app(lambda request: {"status": "made-up"}),
        raise_server_exceptions=False,
    )
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-500-status"},
    )
    assert response.status_code == 500
    assert response.headers[CORRELATION_HEADER] == "corr-500-status"
    assert response.json() == {
        "status": "configuration_error",
        "error": {
            "code": "InternalError",
            "message": "agent sample-agent: the request could not be processed",
        },
    }
    assert "made-up" not in response.text


def test_app_wrapper__malformed_configuration_error_body_maps_to_contained_500() -> (
    None
):
    runtime_app = _runtime_app()
    client = TestClient(
        runtime_app.create_app(
            lambda request: {"status": "configuration_error", "error": "not-an-object"}
        ),
        raise_server_exceptions=False,
    )
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={CORRELATION_HEADER: "corr-500-malformed"},
    )
    assert response.status_code == 500
    assert response.headers[CORRELATION_HEADER] == "corr-500-malformed"
    assert response.json() == {
        "status": "configuration_error",
        "error": {
            "code": "InternalError",
            "message": "agent sample-agent: the request could not be processed",
        },
    }
    assert "not-an-object" not in response.text
