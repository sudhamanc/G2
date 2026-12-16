"""Invoke pipeline tests (task 5.1, design §3.2/§3.3; threat-model F-06).

The spec scenarios: "Idempotency key is forwarded and duplicates return the
original result", "Correlation id is propagated to the target", "Rate limit
is enforced" — plus the F-06 http-mode ``callbackId`` rule and the §4.3
late-registration adoption path.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote

import pytest
from galaxy_common import TmfApiError, TmfErrorKind

from integration_hub import deps, invoke, ssrf, transports
from integration_hub.correlation import CorrelationStore
from integration_hub.domain import ErrorCode
from tests.conftest import (
    FakeDSQL,
    seed_caller,
    seed_mapping,
    seed_system,
)

CALLER = invoke.CallerRow(
    component="inventory-sync",
    client_id="caller-client-1",
    mode="http",
    callback_url="https://inventory-sync.test/callbacks/inventory-sync",
    receiver_secret_arn="galaxy/dev/inventory-sync/callback-hmac",
    function_arn=None,
)


class FakeHttpClient:
    """A stand-in for the SSRF pinning client: records the request and
    returns a canned response (no network)."""

    def __init__(self, *, status: int = 200, body: Any = None) -> None:
        self.status = status
        self.body = body if body is not None else {"activationId": "act-456"}
        self.requests: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> ssrf.HttpResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        body = self.body
        return ssrf.HttpResponse(
            status=self.status,
            headers={},
            body=json.dumps(body).encode("utf-8")
            if not isinstance(body, bytes)
            else body,
        )


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    return hub_env["db"]


def _invoke_request(**overrides: Any) -> invoke.InvokeRequestModel:
    payload: dict[str, Any] = {
        "systemId": "cosmos",
        "operation": "activateService",
        "payload": {"productType": "dia", "siteId": "site-1"},
        "idempotencyKey": "item-42-a1",
        "correlationId": "corr-10",
    }
    payload.update(overrides)
    return invoke.InvokeRequestModel.model_validate(payload)


def test_sync_call_returns_completed(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Sync call through the REST transport" — mapped response,
    completed."""
    seed_system(
        db,
        operations=[
            {
                "name": "getStatus",
                "method": "GET",
                "path": "/status",
                "completion": "sync",
                "responseMapping": "cosmos-resp",
            }
        ],
    )
    seed_mapping(
        db,
        mapping_id="cosmos-resp",
        direction="response",
        expression='{"state": state, "id": activationId}',
    )
    fake = FakeHttpClient(body={"activationId": "act-1", "state": "active"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(
        request=_invoke_request(operation="getStatus"), caller=CALLER
    )
    assert result.status == "completed"
    assert result.data == {"state": "active", "id": "act-1"}


class _FixedTransport:
    """Wraps the fake http client as a RestTransport stand-in."""

    def __init__(self, fake: FakeHttpClient) -> None:
        self._fake = fake
        self.name = "rest"

    def execute(self, req: transports.TransportRequest) -> transports.TransportOutcome:
        # Forward the idempotency key + correlation id like the real transport.
        headers = dict(req.headers)
        if req.idempotency_key:
            headers["Idempotency-Key"] = req.idempotency_key
        if req.correlation_id:
            headers["X-Correlation-Id"] = req.correlation_id
        response = self._fake.request(
            req.method, req.url, headers=headers, body=req.body
        )
        if not 200 <= response.status < 300:
            from integration_hub.domain import classify_http_status

            classified = classify_http_status(response.status)
            # Mirror the real RestTransport: carry the target's HTTP status on
            # the failed outcome (threat-model-2 — the pipeline logs it).
            return transports.TransportOutcome(
                status="failed", http_status=response.status, error=classified.error
            )
        return transports.TransportOutcome(
            status="completed",
            http_status=response.status,
            body=json.loads(response.body),
        )


def test_correlation_id_is_propagated_to_the_target(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: the outbound request carries ``corr-9``."""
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
    fake = FakeHttpClient()
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(
        request=_invoke_request(operation="getStatus", correlationId="corr-9"),
        caller=CALLER,
    )
    assert fake.requests[0]["headers"]["X-Correlation-Id"] == "corr-9"
    assert fake.requests[0]["headers"]["Idempotency-Key"] == "item-42-a1"


def test_callback_operation_returns_accepted_with_external_ref(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Callback operation returns accepted with an external ref" +
    the correlation row is registered (race close)."""
    seed_system(db)  # default callback operation with externalRefPath
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert result.status == "accepted"
    assert result.external_ref == "act-456"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None
    assert row["state"] == "pending"
    assert row["caller"] == "inventory-sync"
    assert row["mode"] == "http"  # from hub_caller at invoke time (F-06)


def test_unknown_system_is_a_business_outcome(db: FakeDSQL) -> None:
    seed_system(db)
    result = invoke.run_invoke(
        request=_invoke_request(systemId="telepathy"), caller=CALLER
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.UNKNOWN_SYSTEM.value
    assert result.error.retryable is False


def test_unknown_operation_is_a_business_outcome(db: FakeDSQL) -> None:
    seed_system(db)
    result = invoke.run_invoke(request=_invoke_request(operation="nope"), caller=CALLER)
    assert result.error is not None
    assert result.error.code == ErrorCode.UNKNOWN_OPERATION.value


def test_unknown_system_on_test_call_is_404(db: FakeDSQL) -> None:
    seed_system(db)
    with pytest.raises(TmfApiError) as excinfo:
        invoke.run_invoke(
            request=_invoke_request(systemId="telepathy"),
            caller=CALLER,
            for_test_call=True,
        )
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND


def test_rate_limit_is_enforced(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Rate limit is enforced" — over the limit → retryable
    rate-limited; the endpoint is never called beyond the limit."""
    seed_system(db, rate_limit={"requestsPerSecond": 0.001, "burst": 1})
    seed_caller(db)
    fake = FakeHttpClient()
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    # Drain the single token.
    first = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert first.status == "accepted"
    second = invoke.run_invoke(
        request=_invoke_request(idempotencyKey="k2"), caller=CALLER
    )
    assert second.status == "failed"
    assert second.error is not None
    assert second.error.code == ErrorCode.RATE_LIMITED.value
    assert second.error.retryable is True
    assert len(fake.requests) == 1  # never called beyond the limit


def test_http_mode_callback_id_is_ignored(
    db: FakeDSQL,
    hub_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F-06: an http-mode caller's ``callbackId`` is ignored — warning logged,
    never stored, never routed to a durable wait."""
    seed_system(db)
    seed_caller(db, mode="http")
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    with caplog.at_level(logging.WARNING):
        result = invoke.run_invoke(
            request=_invoke_request(callbackId="durable-cb-1"), caller=CALLER
        )
    assert result.status == "accepted"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None
    assert "callbackId" not in row  # never stored
    assert any(
        "callbackId-ignored-http-caller" in r.getMessage() for r in caplog.records
    )


def test_durable_mode_callback_id_is_stored(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-06: a durable-mode caller's ``callbackId`` is honored."""
    seed_system(db)
    durable = invoke.CallerRow(
        component="orchestration",
        client_id="orch-client",
        mode="durable",
        callback_url=None,
        receiver_secret_arn=None,
        function_arn="arn:aws:lambda:us-east-2:123456789012:function:orch",
    )
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(
        request=_invoke_request(callbackId="durable-cb-1"), caller=durable
    )
    assert result.status == "accepted"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None
    assert row["callbackId"] == "durable-cb-1"
    assert row["mode"] == "durable"


def test_late_registration_adopts_a_stored_completion(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§4.3: a callback that arrived before the correlation row is adopted —
    routed to the caller now and the row moves to completed."""
    seed_system(db)
    seed_caller(db, mode="http")
    hub_env["secrets"].secrets["galaxy/dev/inventory-sync/callback-hmac"] = (
        "receiver-secret"
    )
    # The late callback stored an audit-only completion first.
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.complete(
        system_id="cosmos",
        external_ref="act-456",
        result={"data": {"state": "active"}},
    )
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert result.status == "accepted"
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None
    assert row["state"] == "completed"  # adopted
    assert row["caller"] == "inventory-sync"
    # The completion was routed to the caller (signed POST recorded).
    assert hub_env["poster"].posts, "the adopted completion was not routed"


def test_adopt_audit_completes_the_durable_wait(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """m-1269 regression: the stub-routed (ADOPT_AUDIT) durable path completes
    the caller's wait. The inline-callback stub delivers before its 202, so the
    late callback stores an audit-only completion BEFORE the hub's correlation
    registration — ADOPT_AUDIT is the normal path for stub-routed durable
    invokes. ``adopt_audit`` writes the callbackId onto the row; the invoke
    must route THAT row. Routing the stale ``register_pending`` snapshot (which
    carries no callbackId) made ``route_completion`` see a durable-mode row with
    ``callbackId=None`` and return False, so the durable callback was never
    sent and the item stalled 'running'. This is the durable counterpart of
    ``test_late_registration_adopts_a_stored_completion`` (http mode)."""
    seed_system(db)
    durable = invoke.CallerRow(
        component="orchestration",
        client_id="orch-client",
        mode="durable",
        callback_url=None,
        receiver_secret_arn=None,
        function_arn="arn:aws:lambda:us-east-2:123456789012:function:orch",
    )
    # The late callback stored an audit-only completion first.
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.complete(
        system_id="cosmos",
        external_ref="act-456",
        result={"data": {"state": "active"}},
    )
    calls: list[dict[str, Any]] = []

    class _FakeLambda:
        def send_durable_execution_callback_success(
            self, **kwargs: Any
        ) -> dict[str, Any]:
            calls.append(kwargs)
            return {}

    deps.set_lambda_client(_FakeLambda())
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(
        request=_invoke_request(callbackId="durable-cb-1"), caller=durable
    )
    assert result.status == "accepted"
    # The durable wait completed: the callback was sent with the callbackId.
    assert len(calls) == 1, (
        "the ADOPT_AUDIT path did not complete the durable wait "
        "(m-1269: the stale row carried no callbackId)"
    )
    assert calls[0]["CallbackId"] == "durable-cb-1"
    payload = json.loads(calls[0]["Result"])
    assert payload["kind"] == "result"
    assert payload["externalRef"] == "act-456"
    assert payload["data"] == {"state": "active"}
    # The row moved to completed + delivered.
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None
    assert row["state"] == "completed"
    assert row["delivered"] is True


def test_duplicate_external_ref_is_rejected(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§4.3: a ref already ``pending``/``completed`` → duplicate-external-ref
    (non-retryable)."""
    seed_system(db)
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="other",
        mode="http",
        operation="activateService",
    )
    fake = FakeHttpClient(body={"activationId": "act-456"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.DUPLICATE_EXTERNAL_REF.value
    assert result.error.retryable is False


def test_mapping_not_active(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3.2 step 5: a referenced mapping with no active version →
    mapping-not-active (non-retryable)."""
    seed_system(
        db,
        operations=[
            {
                "name": "getStatus",
                "method": "GET",
                "path": "/status",
                "completion": "sync",
                "requestMapping": "cosmos-req",  # no active version exists
            }
        ],
    )
    result = invoke.run_invoke(
        request=_invoke_request(operation="getStatus"), caller=CALLER
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.MAPPING_NOT_ACTIVE.value
    assert result.error.retryable is False


def test_ssrf_blocked(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3.2 step 6: a blocked target → ssrf-blocked (non-retryable), no
    network request."""
    seed_system(db, base_url="https://169.254.169.254.nip.io")

    def _private_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        import socket

        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    deps.set_resolver(_private_resolver)
    fake = FakeHttpClient()
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.SSRF_BLOCKED.value
    assert result.error.retryable is False
    assert not fake.requests  # no network request


# --------------------------------------------------------------------------
# D5 idempotency wrapper (the seam's custom persistence layer)
# --------------------------------------------------------------------------


def _tmf_request(body: dict[str, Any]) -> Any:
    from galaxy_common.handler import TmfRequest

    return TmfRequest(
        method="POST",
        path="/invoke",
        headers={},
        query={},
        json=body,
        raw_body=json.dumps(body),
    )


class _FakeContext:
    """The minimal Lambda context the idempotency decorator reads."""

    function_name = "test-hub-invoke"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _seam_gateway(core: Any) -> Any:
    from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec

    return IdempotencyGateway(
        "hub.invoke",
        IdempotencySpec(
            natural_key=lambda req: (req.json or {}).get("idempotencyKey"),
            required=True,
        ),
        core,
        persistence=invoke.seam_persistence(table_name="galaxy-idempotency-test"),
        sleep=lambda _s: None,
    )


def test_duplicate_key_returns_the_original_result_without_a_second_call(
    hub_env: dict[str, Any],
) -> None:
    """Spec: "Idempotency key is forwarded and duplicates return the original
    result" — a ``completed``/``accepted`` result persists; the resubmission
    returns the original result and the target is not called a second time."""
    calls = {"n": 0}

    def core(request: Any) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "statusCode": 200,
            "body": json.dumps({"status": "accepted", "externalRef": "act-1"}),
            "headers": {},
        }

    gateway = _seam_gateway(core)
    request = _tmf_request(
        {
            "systemId": "cosmos",
            "operation": "activateService",
            "payload": {},
            "idempotencyKey": "dup-key-1",
            "correlationId": "corr-1",
        }
    )
    event: dict[str, Any] = {}
    first = gateway.execute(event, _FakeContext(), request)
    second = gateway.execute(event, _FakeContext(), request)
    assert calls["n"] == 1  # the target was called once
    assert json.loads(first["body"]) == json.loads(second["body"])
    assert json.loads(second["body"])["status"] == "accepted"


def test_failed_result_does_not_consume_the_key(hub_env: dict[str, Any]) -> None:
    """D5: a ``failed`` business outcome does not consume the key — the
    caller's retry re-invokes (the persistence layer deletes the record)."""
    calls = {"n": 0}

    def core(request: Any) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error": {
                        "retryable": True,
                        "code": "target-timeout",
                        "message": "x",
                    },
                }
            ),
            "headers": {},
        }

    gateway = _seam_gateway(core)
    request = _tmf_request(
        {
            "systemId": "cosmos",
            "operation": "activateService",
            "payload": {},
            "idempotencyKey": "fail-key-1",
            "correlationId": "corr-1",
        }
    )
    event: dict[str, Any] = {}
    first = gateway.execute(event, _FakeContext(), request)
    second = gateway.execute(event, _FakeContext(), request)
    assert calls["n"] == 2  # the failure released the key; the retry re-invoked
    assert json.loads(first["body"])["status"] == "failed"
    assert json.loads(second["body"])["status"] == "failed"


# ---------------------------------------------------------------------------
# ADR-0018 — invoke path-parameter substitution (task 5.1)
# ---------------------------------------------------------------------------

#: The agreement read operation the registry entry declares (design ›
#: Integration): ``GET /tmf-api/agreementManagement/v5/agreement/{id}`` with
#: ``pathParams: {id: agreementId}``.
_GET_AGREEMENT_OP: dict[str, Any] = {
    "name": "getAgreement",
    "method": "GET",
    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
    "completion": "sync",
    "pathParams": {"id": "agreementId"},
}


def _agreement_request(agreement_id: Any) -> invoke.InvokeRequestModel:
    return _invoke_request(
        operation="getAgreement",
        payload={"agreementId": agreement_id},
    )


def test_path_param_is_substituted_into_the_path(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "A read-by-id operation is invoked with the payload value
    substituted into the path" — ``GET <base>/…/agreement/agr-1``."""
    seed_system(
        db,
        base_url="https://agreement-sim.test",
        operations=[dict(_GET_AGREEMENT_OP)],
    )
    fake = FakeHttpClient(body={"id": "agr-1", "status": "active"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(request=_agreement_request("agr-1"), caller=CALLER)
    assert result.status == "completed"
    assert (
        fake.requests[0]["url"]
        == "https://agreement-sim.test/tmf-api/agreementManagement/v5/agreement/agr-1"
    )
    assert fake.requests[0]["method"] == "GET"


def test_substituted_value_is_url_encoded(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "A substituted value is URL-encoded" — ``agr 1`` → ``agr%201``."""
    seed_system(
        db,
        base_url="https://agreement-sim.test",
        operations=[dict(_GET_AGREEMENT_OP)],
    )
    fake = FakeHttpClient(body={"id": "agr 1"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(request=_agreement_request("agr 1"), caller=CALLER)
    assert "/agreement/agr%201" in fake.requests[0]["url"]
    assert " " not in fake.requests[0]["url"].split("/agreement/", 1)[1]


@pytest.mark.parametrize(
    "entry_id",
    [
        "../../admin",  # path traversal — must not escape the segment
        "x?y=1",  # query injection — must not break out of the path
        "a#b",  # fragment injection
        "a@b:c",  # authority/host injection
    ],
)
def test_path_param_value_cannot_escape_its_segment(
    entry_id: str,
    db: FakeDSQL,
    hub_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TM-13 carry-forward (add-installed-base-read-and-adopt, task 8.3): the
    read-by-id path reuses the hub's ``_resolve_path_params`` verbatim, which
    URL-encodes the substituted value with ``quote(value, safe="")`` — so a
    traversal (``../../admin``), query-injection (``x?y=1``), fragment or
    authority value is percent-encoded and can never break out of its path
    segment or redirect the call. The installed-base ``get{Type}InventoryById``
    read rides this exact mechanism (design › Integration)."""
    seed_system(
        db,
        base_url="https://agreement-sim.test",
        operations=[dict(_GET_AGREEMENT_OP)],
    )
    fake = FakeHttpClient(body={"id": "agr-1", "status": "active"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(request=_agreement_request(entry_id), caller=CALLER)
    url = fake.requests[0]["url"]
    # The value is percent-encoded: the substituted segment is exactly the
    # encoded value, so no raw separator character survives — ``/`` (the
    # traversal), ``?`` (query injection), ``#`` (fragment) and ``@``/``:``
    # (authority) are all percent-encoded and cannot break out of the segment
    # or redirect the call. (``.`` is an unreserved char and stays — harmless:
    # with ``/`` encoded, ``..%2F..%2Fadmin`` is one inert segment.)
    segment = url.split("/agreement/", 1)[1]
    assert segment == quote(entry_id, safe=""), (
        f"the segment is not the encoded value: {url}"
    )
    for raw in ("/", "?", "#", "@", ":"):
        assert raw not in segment, f"raw {raw!r} escaped the segment: {url}"
    # The host is unchanged (no redirect to another authority).
    assert url.startswith(
        "https://agreement-sim.test/tmf-api/agreementManagement/v5/agreement/"
    )


def test_operation_without_path_params_is_unchanged(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Operations without path parameters are unchanged" — the target
    URL is the base endpoint + the operation path verbatim."""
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
    fake = FakeHttpClient(body={"state": "active"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(request=_invoke_request(operation="getStatus"), caller=CALLER)
    assert fake.requests[0]["url"] == "https://cosmos-sim.test/status"


@pytest.mark.parametrize("payload", [{}, {"agreementId": ""}, {"agreementId": None}])
def test_missing_or_empty_path_param_fails_without_calling_the_target(
    db: FakeDSQL,
    hub_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    """Spec: "A missing or empty payload value fails the invoke without calling
    the target" — ``failed`` / ``missing-path-param`` / non-retryable, no
    request sent."""
    seed_system(
        db,
        base_url="https://agreement-sim.test",
        operations=[dict(_GET_AGREEMENT_OP)],
    )
    fake = FakeHttpClient()
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(
        request=_invoke_request(operation="getAgreement", payload=payload),
        caller=CALLER,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.MISSING_PATH_PARAM.value
    assert result.error.retryable is False
    assert "agreementId" in result.error.message
    assert fake.requests == []  # no request was sent to the target


def test_substitution_cannot_redirect_to_another_host(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Substitution cannot redirect the call to another host" — a
    ``//evil.example.com/x`` value is substituted as an encoded path segment
    only; the call stays on the registered host (SSRF guard on the substituted
    URL)."""
    seed_system(
        db,
        base_url="https://agreement-sim.test",
        operations=[dict(_GET_AGREEMENT_OP)],
    )
    fake = FakeHttpClient(body={"id": "x"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(request=_agreement_request("//evil.example.com/x"), caller=CALLER)
    url = fake.requests[0]["url"]
    # The host is still the registered base endpoint …
    assert url.startswith("https://agreement-sim.test/")
    # … and the value is a single encoded path segment (no host breakout).
    assert "%2F%2Fevil.example.com%2Fx" in url
    assert "://evil.example.com" not in url


def test_target_http_status_is_logged_distinctly_on_failure(
    db: FakeDSQL,
    hub_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """threat-model-2: a credential-misconfig 401/403 (classified
    ``target-4xx``) logs the target's HTTP status distinctly so an operator can
    alert on it — the target's response body is never logged."""
    seed_system(db)  # default callback operation
    fake = FakeHttpClient(status=401, body={"detail": "secret-credential-detail"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    with caplog.at_level(logging.WARNING, logger="integration_hub.invoke"):
        result = invoke.run_invoke(request=_invoke_request(), caller=CALLER)
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.TARGET_4XX.value
    failure_logs = [r for r in caplog.records if r.getMessage() == "target-call-failed"]
    assert failure_logs, "a distinct target-failure log record is expected"
    record = failure_logs[0]
    assert getattr(record, "targetHttpStatus", None) == 401
    assert getattr(record, "errorCode", None) == ErrorCode.TARGET_4XX.value
    # The target's response body never reaches the log.
    assert "secret-credential-detail" not in caplog.text


# ---------------------------------------------------------------------------
# ADR-0025 — invoke query-parameter substitution (task 1.1)
# ---------------------------------------------------------------------------

#: The filtered collection-read operation the registry entry declares (design ›
#: Integration): ``GET /tmf-api/productInventory/v4/product`` with the
#: ``queryParams`` mapping (the simulator-era names).
_LIST_PRODUCT_OP: dict[str, Any] = {
    "name": "listProductInventory",
    "method": "GET",
    "path": "/tmf-api/productInventory/v4/product",
    "completion": "sync",
    "queryParams": {
        "customerId": "customerId",
        "siteId": "siteId",
        "specificationId": "specificationId",
        "state": "state",
        "offset": "offset",
        "limit": "limit",
    },
}


def _list_request(payload: dict[str, Any]) -> invoke.InvokeRequestModel:
    return _invoke_request(operation="listProductInventory", payload=payload)


def test_filtered_collection_read_appends_every_present_field(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "A filtered collection read is invoked with payload fields
    appended as query parameters" — all five present fields ride the query,
    **including ``offset=0``** (the falsy-zero pin, SR-TM-2 carry-forward)."""
    seed_system(
        db,
        base_url="https://inventory-sim.test",
        operations=[dict(_LIST_PRODUCT_OP)],
    )
    fake = FakeHttpClient(body=[])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    result = invoke.run_invoke(
        request=_list_request(
            {
                "customerId": "cust-1",
                "siteId": "site-1",
                "state": "active",
                "offset": 0,  # the falsy-zero pin: present, appended
                "limit": 10,
            }
        ),
        caller=CALLER,
    )
    assert result.status == "completed"
    url = fake.requests[0]["url"]
    assert url.startswith(
        "https://inventory-sim.test/tmf-api/productInventory/v4/product?"
    )
    query = url.split("?", 1)[1]
    pairs = dict(part.split("=", 1) for part in query.split("&"))
    assert pairs == {
        "customerId": "cust-1",
        "siteId": "site-1",
        "state": "active",
        "offset": "0",  # offset=0 IS appended — the falsy-zero trap
        "limit": "10",
    }


def test_absent_filter_fields_omit_their_query_parameter(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "An absent filter field omits its query parameter" — missing,
    ``null`` and empty-string fields are all omitted; one operation serves
    filtered, partially filtered and unfiltered reads."""
    seed_system(
        db,
        base_url="https://inventory-sim.test",
        operations=[dict(_LIST_PRODUCT_OP)],
    )
    fake = FakeHttpClient(body=[])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    # Partially filtered: siteId present; customerId missing; state null;
    # specificationId empty string.
    invoke.run_invoke(
        request=_list_request(
            {
                "siteId": "site-1",
                "customerId": None,
                "specificationId": "",
                "offset": 0,
                "limit": 50,
            }
        ),
        caller=CALLER,
    )
    query = fake.requests[0]["url"].split("?", 1)[1]
    pairs = dict(part.split("=", 1) for part in query.split("&"))
    assert pairs == {"siteId": "site-1", "offset": "0", "limit": "50"}
    assert "customerId" not in query
    assert "specificationId" not in query
    assert "state" not in query


def test_query_values_are_url_encoded_and_cannot_inject(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Query parameter values are URL-encoded" — ``cust 1&x=2`` rides
    as ``customerId=cust%201%26x%3D2`` with **no injected parameter**."""
    seed_system(
        db,
        base_url="https://inventory-sim.test",
        operations=[dict(_LIST_PRODUCT_OP)],
    )
    fake = FakeHttpClient(body=[])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(
        request=_list_request({"customerId": "cust 1&x=2", "offset": 0, "limit": 10}),
        caller=CALLER,
    )
    url = fake.requests[0]["url"]
    assert "customerId=cust%201%26x%3D2" in url
    # No injected parameter: the query carries exactly the declared params.
    query = url.split("?", 1)[1]
    names = [part.split("=", 1)[0] for part in query.split("&")]
    assert names == sorted(names)  # deterministic order
    assert set(names) == {"customerId", "limit", "offset"}
    assert "x" not in names


def test_unfiltered_read_carries_only_paging(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unfiltered read (no filter fields in the payload) still carries
    ``offset``/``limit`` (always present in the invoke payload, design ›
    Integration) and nothing else."""
    seed_system(
        db,
        base_url="https://inventory-sim.test",
        operations=[dict(_LIST_PRODUCT_OP)],
    )
    fake = FakeHttpClient(body=[])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(request=_list_request({"offset": 0, "limit": 50}), caller=CALLER)
    query = fake.requests[0]["url"].split("?", 1)[1]
    assert dict(part.split("=", 1) for part in query.split("&")) == {
        "offset": "0",
        "limit": "50",
    }


def test_ssrf_guard_validates_the_fully_built_query_url(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "The SSRF guard validates the fully-built URL" — the guard runs
    on the URL **including** the query string; a call to a non-registered host
    is impossible regardless of the query parameters (host pinning unchanged).
    """
    seed_system(
        db,
        base_url="https://inventory-sim.test",
        operations=[dict(_LIST_PRODUCT_OP)],
    )
    fake = FakeHttpClient(body=[])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    # A hostile value cannot move the host: it stays an encoded query value.
    invoke.run_invoke(
        request=_list_request(
            {"customerId": "//evil.example.com/x", "offset": 0, "limit": 10}
        ),
        caller=CALLER,
    )
    url = fake.requests[0]["url"]
    assert url.startswith("https://inventory-sim.test/")
    assert "://evil.example.com" not in url
    assert "customerId=%2F%2Fevil.example.com%2Fx" in url


def test_operation_without_query_params_is_unchanged(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: "Operations without query parameters are unchanged" — the target
    URL is the base endpoint + the operation path verbatim (no ``?``), even
    when the payload carries fields that would have been query values."""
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
    fake = FakeHttpClient(body={"state": "active"})
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _FixedTransport(fake))
    invoke.run_invoke(
        request=_invoke_request(
            operation="getStatus", payload={"customerId": "cust-1", "offset": 0}
        ),
        caller=CALLER,
    )
    assert fake.requests[0]["url"] == "https://cosmos-sim.test/status"
    assert "?" not in fake.requests[0]["url"]


def test_build_query_string_pure_semantics() -> None:
    """The pure substitution helper: falsy-zero present, bools/non-scalars
    omitted, deterministic (sorted) order."""
    declared = {"offset": "offset", "limit": "limit", "state": "state"}
    # Integer zero is present; float zero is present; empty string omitted.
    assert (
        invoke._build_query_string(
            query_params=declared, payload={"offset": 0, "limit": 0.0, "state": ""}
        )
        == "?limit=0.0&offset=0"
    )
    # Booleans and non-scalars are omitted (not a pinned query-value class).
    assert (
        invoke._build_query_string(
            query_params={"state": "state", "limit": "limit"},
            payload={"state": True, "limit": ["a"]},
        )
        == ""
    )
    # A malformed declaration (non-string field) is omitted defensively.
    assert (
        invoke._build_query_string(
            query_params={"state": 5}, payload={"state": "active"}
        )
        == ""
    )
