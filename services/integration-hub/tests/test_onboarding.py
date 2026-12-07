"""Onboarding backend tests (task 4.4, design §7; threat-model F-05/F-08).

The spec scenario "Upload an OpenAPI description" (valid stored +
retrievable; invalid → 400), the F-05 upload guards (oversize → 400 before
parsing, alias bomb → 400, nosniff header, never text/html) and the F-08
test-call audit record.
"""

from __future__ import annotations

import logging
from typing import Any

import boto3
import pytest
from galaxy_common import TmfApiError, TmfErrorKind

from integration_hub import onboarding
from tests.conftest import BUCKET, FakeDSQL, seed_system

VALID_YAML = """\
openapi: 3.1.0
info:
  title: Cosmos Fulfillment API
  version: 1.0.0
paths:
  /services/activations:
    post:
      summary: Activate a service
      responses:
        "202":
          description: Accepted
"""

VALID_JSON = (
    '{"openapi": "3.1.0", "info": {"title": "T", "version": "1.0.0"},'
    ' "paths": {"/health": {"get": {"responses": {"200": {"description": "ok"}}}}}}'
)


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    seed_system(hub_env["db"])
    return hub_env["db"]


def test_upload_valid_description(db: FakeDSQL, hub_env: dict[str, Any]) -> None:
    """Spec: the description is stored, retrievable for that system."""
    resource = onboarding.upload_openapi(
        {"systemId": "cosmos", "format": "yaml", "content": VALID_YAML},
        actor="engineer-1",
    )
    assert resource["systemId"] == "cosmos"
    assert resource["version"] == 1
    assert resource["format"] == "yaml"
    assert resource["checksum"].startswith("sha256:")
    # The object is stored in the hub bucket.
    s3 = boto3.client("s3")
    objects = s3.list_objects_v2(Bucket=BUCKET)["Contents"]
    assert objects[0]["Key"] == "openapi/cosmos/1.yaml"
    # Retrieval serves the upload format's explicit content type + nosniff.
    body, content_type = onboarding.get_content(resource["id"])
    assert content_type == "application/yaml"
    assert body.decode("utf-8") == VALID_YAML


def test_upload_json_description(db: FakeDSQL) -> None:
    resource = onboarding.upload_openapi(
        {"systemId": "cosmos", "format": "json", "content": VALID_JSON},
        actor="engineer-1",
    )
    _, content_type = onboarding.get_content(resource["id"])
    assert content_type == "application/json"


def test_invalid_description_is_rejected(db: FakeDSQL) -> None:
    """Spec: an upload that is not a valid OpenAPI description → 400."""
    with pytest.raises(TmfApiError) as excinfo:
        onboarding.upload_openapi(
            {"systemId": "cosmos", "format": "yaml", "content": "not: [valid: openapi"},
            actor="engineer-1",
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    # No paths object → rejected.
    with pytest.raises(TmfApiError) as excinfo:
        onboarding.upload_openapi(
            {
                "systemId": "cosmos",
                "format": "json",
                "content": '{"openapi": "3.1.0", "info": {}}',
            },
            actor="engineer-1",
        )
    assert excinfo.value.reason == "InvalidOpenApiDescription"
    # openapi not 3.x → rejected.
    with pytest.raises(TmfApiError):
        onboarding.upload_openapi(
            {
                "systemId": "cosmos",
                "format": "json",
                "content": '{"openapi": "2.0", "paths": {}}',
            },
            actor="engineer-1",
        )


def test_oversize_upload_is_rejected_before_parsing(db: FakeDSQL) -> None:
    """F-05: content over 1 MiB → 400 before parsing."""
    oversize = VALID_YAML + ("#" * (onboarding.MAX_CONTENT_BYTES + 1))
    with pytest.raises(TmfApiError) as excinfo:
        onboarding.upload_openapi(
            {"systemId": "cosmos", "format": "yaml", "content": oversize},
            actor="engineer-1",
        )
    assert excinfo.value.reason == "InvalidOpenApiDescription"


def test_alias_bomb_is_rejected(db: FakeDSQL) -> None:
    """F-05: a billion-laughs-style YAML bomb → 400, never expanded. Each
    level references the previous one 9 times — the expansion grows 9^N."""
    lines = ['a: &a ["x","x","x","x","x","x","x","x","x"]']
    for i in range(12):
        prev = "a" if i == 0 else f"b{i - 1}"
        refs = " ".join(f"*{prev}" for _ in range(9))
        lines.append(f"b{i}: &b{i} [{refs}]")
    lines.append("openapi: 3.1.0")
    lines.append("paths: {}")
    bomb = "\n".join(lines) + "\n"
    with pytest.raises(TmfApiError) as excinfo:
        onboarding.upload_openapi(
            {"systemId": "cosmos", "format": "yaml", "content": bomb},
            actor="engineer-1",
        )
    assert excinfo.value.reason == "InvalidOpenApiDescription"


def test_unknown_system_reference(db: FakeDSQL) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        onboarding.upload_openapi(
            {"systemId": "telepathy", "format": "json", "content": VALID_JSON},
            actor="engineer-1",
        )
    assert excinfo.value.reason == "UnknownReference"


def test_content_route_headers(
    db: FakeDSQL,
    hub_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-05: the content route serves the explicit content type + nosniff,
    never text/html (the router's custom handler)."""
    from galaxy_common import auth as galaxy_auth

    from integration_hub import router

    resource = onboarding.upload_openapi(
        {"systemId": "cosmos", "format": "yaml", "content": VALID_YAML},
        actor="engineer-1",
    )
    event = {
        "requestContext": {
            "http": {
                "method": "GET",
                "path": f"/tmf-api/integrationHubManagement/v5/openApiDescription/{resource['id']}/content",
            }
        },
        "headers": {},
    }
    # The route is authenticated (no token → 401 TMF shape, not the content).
    response = router.handler(event, None)
    assert response["statusCode"] == 401
    # With an authenticated engineer (Cedar allow), the content is served with
    # the explicit content type + nosniff. The fake authenticate stages the
    # verified caller in the contextvar (as the real one does).
    engineer = galaxy_auth.Caller(
        kind="user", subject="engineer-1", roles=("integrationEngineer",)
    )

    def _fake_authenticate(event: Any, config: Any) -> Any:
        galaxy_auth._current_caller.set(engineer)
        return engineer

    monkeypatch.setattr(galaxy_auth, "authenticate", _fake_authenticate)
    response = router.handler(event, None)
    assert response["statusCode"] == 200
    assert response["headers"]["content-type"] == "application/yaml"
    assert response["headers"]["x-content-type-options"] == "nosniff"
    assert "text/html" not in response["headers"]["content-type"]


def test_test_call_audit_record(
    db: FakeDSQL,
    hub_env: dict[str, Any],
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-08: every test call writes the audit record (structured log) + the
    HubTestCall metric."""
    from integration_hub import ssrf

    # Block the real network: the pinned socket always refuses (the transport
    # classifies it connection-error after the one immediate retry).
    def _refuse(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionRefusedError("test blocks the network")

    monkeypatch.setattr(ssrf, "_open_pinned_socket", _refuse)

    # Seed an active mapping + a sync operation.
    from tests.conftest import seed_mapping

    seed_mapping(db, mapping_id="cosmos-req", direction="request")
    seed_system(
        db,
        operations=[
            {
                "name": "getStatus",
                "method": "GET",
                "path": "/status",
                "completion": "sync",
                "requestMapping": "cosmos-req",
            }
        ],
    )
    with caplog.at_level(logging.INFO, logger="integration_hub.test_call"):
        envelope = onboarding.create_test_call(
            {"systemId": "cosmos", "operation": "getStatus", "payload": {}},
            actor="engineer-1",
        )
    assert envelope["status"] == "failed"  # no real target — classified failure
    records = [r for r in caplog.records if getattr(r, "event", None) == "hub.testCall"]
    assert records, "the F-08 audit record was not emitted"
    record = records[0]
    assert record.actor == "engineer-1"
    assert record.systemId == "cosmos"
    assert record.operation == "getStatus"
    assert record.outcome  # result status or error code


def test_two_test_calls_by_one_actor_reach_the_target_as_distinct_operations(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-03: the forwarded idempotency key is unique **per test call**.

    A deduping target (the stub dedupes on ``Idempotency-Key``) must treat a
    second, different test call by the same engineer as a new operation —
    the fixed per-actor key (``test-call:{actor}``) made the re-test loop
    return the first call's stale result as a silent success."""
    from integration_hub import transports

    seed_system(
        db,
        operations=[
            {
                "name": "getStatus",
                "method": "GET",
                "path": "/status",
                "completion": "sync",
            }
        ],
    )
    recorded: list[str | None] = []

    class _RecordingTransport:
        name = "rest"

        def execute(
            self, req: transports.TransportRequest
        ) -> transports.TransportOutcome:
            recorded.append(req.idempotency_key)
            return transports.TransportOutcome(
                status="completed", http_status=200, body={"state": "active"}
            )

    monkeypatch.setattr(
        transports, "RestTransport", lambda **kw: _RecordingTransport()
    )

    first = onboarding.create_test_call(
        {"systemId": "cosmos", "operation": "getStatus", "payload": {}},
        actor="engineer-1",
    )
    second = onboarding.create_test_call(
        {"systemId": "cosmos", "operation": "getStatus", "payload": {"changed": True}},
        actor="engineer-1",
    )

    assert first["status"] == "completed"
    assert second["status"] == "completed"
    assert len(recorded) == 2, "both test calls must reach the target"
    assert recorded[0] != recorded[1], (
        "the two test calls forwarded the same idempotency key — a deduping "
        "target would return the first call's stale result (CR-03)"
    )
    assert all(key and key.startswith("test-call:engineer-1:") for key in recorded)
