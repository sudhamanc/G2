"""Unit tests for galaxy_common.idempotency (tasks 7.1, 7.2).

DynamoDB is mocked with moto; the Lambda context is a stub. No AWS needed.
"""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
)
from moto import mock_aws

from galaxy_common.idempotency import (
    GALAXY_IDEMPOTENCY_KEY_FIELD,
    GALAXY_IDEMPOTENCY_KEY_PREFIX,
    IdempotencyGateway,
    IdempotencySpec,
    build_effective_key,
    resolve_idempotency_key,
    resolve_principal,
)
from galaxy_common.invocation import use_lambda_context
from galaxy_common.secrets import SecretLeakError
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

TABLE = "galaxy-idempotency-test"
SECRET_40 = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # 40-char base64 (TM-03)


def _api_event(
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    request_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Minimal API Gateway HTTP API v2 event (local to these tests)."""
    context: dict[str, Any] = {"http": {"method": "POST", "path": "/test"}}
    if request_context:
        context.update(request_context)
    event: dict[str, Any] = {
        "version": "2.0",
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "requestContext": context,
        "isBase64Encoded": False,
    }
    if body is not None:
        event["body"] = body if isinstance(body, str) else json.dumps(body)
    return event


class FakeLambdaContext:
    function_name = "test-func"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


@pytest.fixture
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table; yields its name."""
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "5")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield TABLE


def _gateway(
    core: Any, handler_name: str = "test-handler", spec: IdempotencySpec | None = None
) -> IdempotencyGateway:
    return IdempotencyGateway(
        handler_name,
        spec or IdempotencySpec(natural_key=lambda r: (r.json or {}).get("externalId")),
        core,
        persistence=DynamoDBPersistenceLayer(
            table_name=os.environ["IDEMPOTENCY_TABLE_NAME"]
        ),
        sleep=lambda _s: time.sleep(0.01),
    )


def _request(
    headers: dict[str, str], body: dict[str, Any] | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        headers={k.lower(): v for k, v in headers.items()}, json=body or {}
    )


# --------------------------------------------------------------------------
# 7.1 — key resolution
# --------------------------------------------------------------------------


def test_header_wins_over_natural_key() -> None:
    spec = IdempotencySpec(natural_key=lambda r: (r.json or {}).get("externalId"))
    request = _request({"Idempotency-Key": "header-key"}, {"externalId": "nat-key"})
    assert resolve_idempotency_key(request, spec) == "header-key"


def test_natural_key_used_when_no_header() -> None:
    spec = IdempotencySpec(natural_key=lambda r: (r.json or {}).get("externalId"))
    request = _request({}, {"externalId": "nat-key"})
    assert resolve_idempotency_key(request, spec) == "nat-key"


def test_missing_key_raises_400_missing_idempotency_key() -> None:
    spec = IdempotencySpec(natural_key=lambda r: (r.json or {}).get("externalId"))
    request = _request({}, {})
    with pytest.raises(TmfApiError) as exc_info:
        resolve_idempotency_key(request, spec)
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "MissingIdempotencyKey"
    status, body = tmf_error_response(exc_info.value)
    assert status == 400
    assert body["code"] and body["reason"]


def test_required_false_returns_none() -> None:
    spec = IdempotencySpec(natural_key=None, required=False)
    assert resolve_idempotency_key(_request({}, {}), spec) is None


def test_missing_idempotency_table_name_raises_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review-code-4: a missing IDEMPOTENCY_TABLE_NAME fails with a clear
    RuntimeError naming the variable — not an opaque KeyError at import."""
    monkeypatch.delenv("IDEMPOTENCY_TABLE_NAME", raising=False)

    def core(request: Any) -> dict[str, Any]:
        return {"statusCode": 200, "body": "{}", "headers": {}}

    # No persistence injected and no env var -> the gateway resolves lazily and
    # raises a clear RuntimeError on the first keyed invocation.
    gateway = IdempotencyGateway(
        "h", IdempotencySpec(natural_key=None), core, sleep=lambda _s: None
    )
    event = _api_event(headers={"Idempotency-Key": "key-1"}, body={})
    request = _request({"Idempotency-Key": "key-1"}, {})

    with pytest.raises(RuntimeError, match="IDEMPOTENCY_TABLE_NAME"):
        gateway.execute(event, FakeLambdaContext(), request)


def test_required_false_no_key_executes_core_without_idempotency(
    moto_table: str,
) -> None:
    """review-code-1 regression: with ``required=False`` and no key, the gateway
    runs the core directly (no stamped-key decorator) — the command executes and
    no DynamoDB record is written (previously this raised IdempotencyKeyError)."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 200, "body": json.dumps({"ok": True}), "headers": {}}

    gateway = _gateway(core, spec=IdempotencySpec(natural_key=None, required=False))
    event = _api_event(body={})  # no Idempotency-Key header, no natural key
    request = _request({}, {})

    result = gateway.execute(event, FakeLambdaContext(), request)

    assert counter[0] == 1  # the core executed exactly once
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == {"ok": True}
    # No idempotency record was written (the command ran without idempotency).
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []


def test_core_tmf_api_error_is_not_persisted(moto_table: str) -> None:
    """ICA-03 (gateway level): when the core raises ``TmfApiError`` the error
    propagates through the ``@idempotent`` decorator and **no record is
    persisted** — a retry with the same key re-executes instead of replaying
    the stale error response."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="TestOutage")

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-err"}, body={})
    request = _request({"Idempotency-Key": "key-err"}, {})

    with pytest.raises(TmfApiError) as exc_info:
        gateway.execute(event, context, request)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE

    # Nothing persisted — the key was not consumed.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # A retry with the same key re-executes the core.
    with pytest.raises(TmfApiError):
        gateway.execute(event, context, request)
    assert counter[0] == 2


def test_read_only_method_skips_idempotency(moto_table: str) -> None:
    """ICA-13: a GET carrying an ``Idempotency-Key`` header is never
    idempotency-wrapped — the core runs directly and no record is persisted
    (a read is never replayed as a stale response for 24 h)."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 200, "body": json.dumps({"n": counter[0]}), "headers": {}}

    gateway = _gateway(core, spec=IdempotencySpec(natural_key=None, required=False))
    event = _api_event(headers={"Idempotency-Key": "key-read"}, body={})
    request = SimpleNamespace(
        headers={"idempotency-key": "key-read"}, json={}, method="GET"
    )

    first = gateway.execute(event, FakeLambdaContext(), request)
    second = gateway.execute(event, FakeLambdaContext(), request)

    # The core executed for every request (no replay of a stored response).
    assert counter[0] == 2
    assert json.loads(first["body"])["n"] == 1
    assert json.loads(second["body"])["n"] == 2
    # No idempotency record was written for the read.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []


def test_resolve_principal_reads_only_verified_claims() -> None:
    # sub wins; client_id is the M2M fallback.
    assert (
        resolve_principal(
            {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": "u-1"}}}}}
        )
        == "u-1"
    )
    assert (
        resolve_principal(
            {
                "requestContext": {
                    "authorizer": {"jwt": {"claims": {"client_id": "c-1"}}}
                }
            }
        )
        == "c-1"
    )
    # No authorizer context (pre-change-3) -> anonymous; a spoofing header cannot
    # change it (the principal is never read from headers).
    spoofing = _api_event(
        headers={"X-Principal": "attacker", "Authorization": "Bearer x"}
    )
    assert resolve_principal(spoofing) == "anonymous"
    # claims as a JSON string are also handled.
    assert (
        resolve_principal(
            {
                "requestContext": {
                    "authorizer": {"jwt": {"claims": json.dumps({"sub": "u-2"})}}
                }
            }
        )
        == "u-2"
    )


# --------------------------------------------------------------------------
# 7.2 — the idempotent command wrapper
# --------------------------------------------------------------------------


def test_sequential_duplicate_returns_original(moto_table: str) -> None:
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 201, "body": json.dumps({"id": "order-1"}), "headers": {}}

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(
        headers={"Idempotency-Key": "key-1"}, body={"externalId": "ext-1"}
    )
    request = _request({"Idempotency-Key": "key-1"}, {"externalId": "ext-1"})

    first = gateway.execute(event, context, request)
    second = gateway.execute(event, context, request)

    assert counter[0] == 1  # side effect exactly once
    assert first == second  # same status + body
    assert first["statusCode"] == 201
    assert json.loads(first["body"]) == {"id": "order-1"}


def test_record_key_is_entry_independent_across_lambda_names(
    moto_table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RC-1 / m-0943: the record key must not embed ``AWS_LAMBDA_FUNCTION_NAME``.

    The REST router and the async command-consumer are different Lambdas; a
    cross-entry duplicate (the same key + principal submitted through the
    other entry) must hit the SAME record — the core runs exactly once and
    the stored key carries the fixed prefix, not the function name."""
    import boto3

    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 201, "body": json.dumps({"id": "order-1"}), "headers": {}}

    request = _request({"Idempotency-Key": "key-cross"})

    # Entry 1: the "router" Lambda.
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "galaxy-dev-pm-router")
    first = _gateway(core).execute({}, FakeLambdaContext(), request)
    assert first["statusCode"] == 201

    # Entry 2: the "command-consumer" Lambda — a different function name.
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "galaxy-dev-pm-commandconsumer")
    second = _gateway(core).execute({}, FakeLambdaContext(), request)

    assert counter[0] == 1  # the cross-entry duplicate replayed, not re-executed
    assert second == first

    # The stored record key carries the fixed prefix and neither function name.
    table = boto3.client("dynamodb", region_name="us-east-2")
    items = table.scan(TableName=moto_table)["Items"]
    ids = [item["id"]["S"] for item in items]
    assert len(ids) == 1
    assert ids[0].startswith("galaxy-idempotency#")
    assert "galaxy-dev-pm-router" not in ids[0]
    assert "galaxy-dev-pm-commandconsumer" not in ids[0]


def test_peek_duplicate_returns_none_and_never_executes(moto_table: str) -> None:
    """RC-4 / m-0946: the public pre-check is ``None`` when no record exists
    — and it never executes the core (it only reads)."""
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 201, "body": "{}", "headers": {}}

    gateway = _gateway(core)
    assert gateway.peek_duplicate("user-1", "key-peek") is None
    assert counter[0] == 0


def test_peek_duplicate_returns_stored_response_after_completion(
    moto_table: str,
) -> None:
    """After a completed execution the pre-check returns the stored original
    response — the fast path the async command entry uses (R12)."""

    def core(event: dict[str, Any]) -> dict[str, Any]:
        return {"statusCode": 201, "body": json.dumps({"id": "order-1"}), "headers": {}}

    gateway = _gateway(core)
    event: dict[str, Any] = {}
    request = _request({"Idempotency-Key": "key-peek"}, {})
    first = gateway.execute(event, FakeLambdaContext(), request)

    # Scope the pre-check by the SAME principal the execution resolved
    # (resolve_principal reads the verified-caller contextvar, then the
    # event's JWT claims — here neither, so "anonymous").
    stored = gateway.peek_duplicate(resolve_principal(event), "key-peek")
    assert stored == first


def test_peek_duplicate_returns_none_while_in_progress(moto_table: str) -> None:
    """An IN_PROGRESS record is not a completed duplicate — the pre-check
    returns ``None`` (execute's bounded wait loop owns the race)."""
    persistence = DynamoDBPersistenceLayer(table_name=moto_table)
    persistence.configure(
        config=IdempotencyConfig(
            event_key_jmespath=GALAXY_IDEMPOTENCY_KEY_FIELD,
            raise_on_no_idempotency_key=True,
            expires_after_seconds=86400,
        ),
        key_prefix=GALAXY_IDEMPOTENCY_KEY_PREFIX,
    )
    effective = build_effective_key("test-handler", "user-1", "key-inprog")
    persistence.save_inprogress(
        {GALAXY_IDEMPOTENCY_KEY_FIELD: effective}, remaining_time_in_millis=300000
    )

    gateway = _gateway(lambda event: {"statusCode": 200, "body": "{}", "headers": {}})
    assert gateway.peek_duplicate("user-1", "key-inprog") is None


def test_natural_key_dedupe(moto_table: str) -> None:
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 201, "body": json.dumps({"id": "order-1"}), "headers": {}}

    gateway = _gateway(core)
    context = FakeLambdaContext()
    # No Idempotency-Key header — the natural key (externalId) dedupes.
    event = _api_event(body={"externalId": "ext-dup"})
    request = _request({}, {"externalId": "ext-dup"})

    first = gateway.execute(event, context, request)
    second = gateway.execute(event, context, request)

    assert counter[0] == 1
    assert first == second


def test_different_keys_independent(moto_table: str) -> None:
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {"statusCode": 201, "body": json.dumps({"n": counter[0]}), "headers": {}}

    gateway = _gateway(core)
    context = FakeLambdaContext()

    r1 = gateway.execute(
        _api_event(headers={"Idempotency-Key": "key-A"}, body={}),
        context,
        _request({"Idempotency-Key": "key-A"}, {}),
    )
    r2 = gateway.execute(
        _api_event(headers={"Idempotency-Key": "key-B"}, body={}),
        context,
        _request({"Idempotency-Key": "key-B"}, {}),
    )

    assert counter[0] == 2  # each key executes once
    assert json.loads(r1["body"])["n"] == 1
    assert json.loads(r2["body"])["n"] == 2


def test_concurrent_duplicates_execute_once(moto_table: str) -> None:
    counter = [0]
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def core(event: dict[str, Any]) -> dict[str, Any]:
        with lock:
            counter[0] += 1
        time.sleep(0.15)  # hold the IN_PROGRESS window open
        return {"statusCode": 201, "body": json.dumps({"id": "order-1"}), "headers": {}}

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-conc"}, body={})
    request = _request({"Idempotency-Key": "key-conc"}, {})

    results: list[dict[str, Any] | None] = [None, None]

    def invoke(idx: int) -> None:
        barrier.wait()
        results[idx] = gateway.execute(event, context, request)

    threads = [threading.Thread(target=invoke, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert counter[0] == 1  # exactly one execution
    assert results[0] == results[1]  # both received the original result
    assert results[0] is not None
    assert results[0]["statusCode"] == 201


def test_same_key_different_principals_independent(moto_table: str) -> None:
    """TM-01: two principals presenting the same key value get independent results."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        # The core receives the already-parsed request (review-code-3); it does
        # not need the event. Each execution stamps a distinct body so a
        # cross-caller replay would be visible.
        counter[0] += 1
        return {
            "statusCode": 201,
            "body": json.dumps({"n": counter[0]}),
            "headers": {},
        }

    gateway = _gateway(core, handler_name="h", spec=IdempotencySpec(natural_key=None))
    context = FakeLambdaContext()
    same_key = {"Idempotency-Key": "shared-key"}
    event_a = _api_event(
        headers=same_key,
        body={},
        request_context={"authorizer": {"jwt": {"claims": {"sub": "user-A"}}}},
    )
    event_b = _api_event(
        headers=same_key,
        body={},
        request_context={"authorizer": {"jwt": {"claims": {"client_id": "client-B"}}}},
    )
    request = _request(same_key, {})

    res_a = gateway.execute(event_a, context, request)
    res_b = gateway.execute(event_b, context, request)

    # Each principal executed independently (no cross-caller replay): A stored
    # body {"n": 1}, B stored its own {"n": 2}. If B had reused A's key it would
    # have received A's stored body {"n": 1} without executing.
    assert json.loads(res_a["body"])["n"] == 1
    assert json.loads(res_b["body"])["n"] == 2
    assert counter[0] == 2  # each principal executed independently

    # Store keys differ by principal prefix.
    eff_a = build_effective_key("h", "user-A", "shared-key")
    eff_b = build_effective_key("h", "client-B", "shared-key")
    assert eff_a != eff_b
    assert eff_a.startswith("h#user-A#")
    assert eff_b.startswith("h#client-B#")

    # Two distinct records exist in the store.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert len(items) == 2


def test_secret_in_response_body_not_persisted(moto_table: str) -> None:
    """TM-04: a secret-shaped body raises before persistence; the key is not consumed."""
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 200,
            "body": json.dumps({"credential": SECRET_40}),
            "headers": {},
        }

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-secret"}, body={})
    request = _request({"Idempotency-Key": "key-secret"}, {})

    with pytest.raises(SecretLeakError):
        gateway.execute(event, context, request)

    # The IN_PROGRESS record was deleted — nothing persisted, key not consumed.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # A retry with the same key re-executes (the key was not burned).
    with pytest.raises(SecretLeakError):
        gateway.execute(event, context, request)
    assert counter[0] == 2


def test_secret_in_response_headers_not_persisted(moto_table: str) -> None:
    """SEC-02: a secret-shaped value in the stored response *headers* is also
    rejected before persistence (the guard covers headers, not just the body)."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 200,
            "body": json.dumps({"ok": True}),
            # A bare 40-char secret access key as the header value (the
            # word-boundary-anchored pattern catches standalone tokens).
            "headers": {"x-api-key": SECRET_40},
        }

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-hdr-secret"}, body={})
    request = _request({"Idempotency-Key": "key-hdr-secret"}, {})

    with pytest.raises(SecretLeakError):
        gateway.execute(event, context, request)

    # Nothing persisted (the guard ran before the store write); key not consumed.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []
    with pytest.raises(SecretLeakError):
        gateway.execute(event, context, request)
    assert counter[0] == 2


def test_presigned_upload_url_response_is_persisted_and_replayed(
    moto_table: str,
) -> None:
    """SR-PD-1 (m-2384): a realistic SigV4-presigned upload-intent response
    passes the guard, persists and replays — the production upload flow.

    The harness suites missed this because their fake S3 presigns a plain URL;
    this drives the real gateway with the SigV4 parameter shapes boto3 embeds
    under temporary STS credentials (X-Amz-Credential=ASIA… +
    X-Amz-Security-Token=…). Before the fix the guard rejected the response,
    deleted the IN_PROGRESS record and every POST /document/uploadIntent 500'd.
    """
    presigned = (
        "https://galaxy-dev-project-documents.s3.us-east-2.amazonaws.com/"
        "project-documents-staging/proj-1/upload-1"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=ASIAIOSFODNN7EXAMPLE%2F20261220%2Fus-east-2%2Fs3%2Faws4_request"
        "&X-Amz-Date=20261220T120000Z&X-Amz-Expires=900"
        "&X-Amz-Security-Token=IQoJb3JpZ2luX2VjEvv//%2F8wQEEAEIAWi8VVn4ZnQr"
        "JgK8p7Vt2mWdEi0yZ1AaBbCcDdEeFfGgHhIiJjKkLlMmNnOoPpQqRrSsTtUuVvWwXxYyZz%3D"
        "&X-Amz-SignedHeaders=host"
        "&X-Amz-Signature=304e51f9eb8f4a9d5d5f5d0a1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f"
    )
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 200,
            "body": json.dumps(
                {"id": "doc-1", "uploadUrl": presigned, "expiresIn": 900}
            ),
            "headers": {"content-type": "application/json"},
        }

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-intent"}, body={})
    request = _request({"Idempotency-Key": "key-intent"}, {})

    first = gateway.execute(event, context, request)
    second = gateway.execute(event, context, request)
    # The intent ran once; the duplicate replayed the stored original offer
    # (including the presigned URL — the design intends it to be stored).
    assert counter[0] == 1
    assert first == second
    assert json.loads(str(first["body"]))["uploadUrl"] == presigned


def test_clean_headers_pass_the_guard(moto_table: str) -> None:
    """The headers guard is a backstop, not a blanket rejection: ordinary
    response headers (content-type, correlation id) persist and replay."""
    counter = [0]

    def core(request: Any) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 201,
            "body": json.dumps({"id": "order-1"}),
            "headers": {"content-type": "application/json"},
        }

    gateway = _gateway(core)
    context = FakeLambdaContext()
    event = _api_event(headers={"Idempotency-Key": "key-clean-hdr"}, body={})
    request = _request({"Idempotency-Key": "key-clean-hdr"}, {})

    first = gateway.execute(event, context, request)
    second = gateway.execute(event, context, request)
    assert counter[0] == 1
    assert first == second


def test_wait_budget_exceeded_returns_503(
    moto_table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-progress record that never completes yields 503 CommandInProgress in budget."""
    monkeypatch.setenv("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "0.2")
    started = threading.Event()
    release = threading.Event()

    def core(event: dict[str, Any]) -> dict[str, Any]:
        started.set()
        release.wait(timeout=5)  # hold the IN_PROGRESS window open
        return {"statusCode": 200, "body": "{}", "headers": {}}

    gateway = _gateway(core)
    event = _api_event(headers={"Idempotency-Key": "key-stuck"}, body={})
    request = _request({"Idempotency-Key": "key-stuck"}, {})

    # A first execution blocks in the core, holding the record IN_PROGRESS.
    holder = threading.Thread(
        target=lambda: gateway.execute(event, FakeLambdaContext(), request)
    )
    holder.start()
    assert started.wait(timeout=5), "first execution did not start"

    # A concurrent submission hits AlreadyInProgress -> the wait loop -> budget.
    start = time.monotonic()
    with pytest.raises(TmfApiError) as exc_info:
        gateway.execute(event, FakeLambdaContext(), request)
    elapsed = time.monotonic() - start

    release.set()
    holder.join(timeout=5)

    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "CommandInProgress"
    status, body = tmf_error_response(exc_info.value)
    assert status == 503
    assert body["code"] and body["reason"]
    assert elapsed < 5.0  # bounded by the wait budget, not the default 30 s


class _DeadlineContext:
    """A Lambda context whose remaining time is a fixed short deadline — the
    invocation is killed when it passes (test-1: a killed invocation must not
    strand its idempotency record)."""

    function_name = "test-func"

    def __init__(self, remaining_ms: int) -> None:
        self._remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining_ms


def test_stranded_in_progress_record_self_heals_on_redispatch(
    moto_table: str,
) -> None:
    """test-1 regression: an invocation killed at its own timeout used to
    strand the key IN_PROGRESS for the full 24 h TTL — no in-progress expiry
    was recorded (the Lambda context was never registered), so every
    same-key re-dispatch was blocked with 503 (test-report §10.14). With the
    context registered, the record carries ``in_progress_expiry`` = the
    invocation's deadline; once it passes, the next re-dispatch's conditional
    write overwrites the stranded record and re-invokes."""
    counter = [0]
    started = threading.Event()
    release = threading.Event()

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        if counter[0] == 1:
            started.set()
            release.wait(timeout=5)  # the first invocation dies at its deadline
        return {
            "statusCode": 201,
            "body": json.dumps({"n": counter[0]}),
            "headers": {},
        }

    gateway = _gateway(core)
    event = _api_event(headers={"Idempotency-Key": "key-stranded"}, body={})
    request = _request({"Idempotency-Key": "key-stranded"}, {})

    holder = threading.Thread(
        target=lambda: gateway.execute(event, _DeadlineContext(100), request)
    )
    holder.start()
    assert started.wait(timeout=5), "first execution did not start"
    # Wait past the first invocation's deadline: its record is stranded
    # IN_PROGRESS (the invocation is dead; the thread still holds the core).
    time.sleep(0.3)

    # The sweeper's same-key re-dispatch must re-invoke, not 503.
    result = gateway.execute(event, FakeLambdaContext(), request)
    assert result["statusCode"] == 201
    assert counter[0] == 2  # re-invoked — the stranded record did not block

    release.set()
    holder.join(timeout=5)


def test_wait_for_duplicate_reinvokes_when_in_progress_expiry_passes(
    moto_table: str,
) -> None:
    """test-1 regression (defense in depth): a duplicate arriving while the
    first execution is still within its deadline waits; when the first
    execution's deadline passes during the wait (the invocation is dead — the
    record is stranded, not in flight), the wait loop re-invokes instead of
    polling the full budget and 503ing."""
    counter = [0]
    started = threading.Event()
    release = threading.Event()

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        if counter[0] == 1:
            started.set()
            release.wait(timeout=5)
        return {
            "statusCode": 201,
            "body": json.dumps({"n": counter[0]}),
            "headers": {},
        }

    gateway = _gateway(core)
    event = _api_event(headers={"Idempotency-Key": "key-race"}, body={})
    request = _request({"Idempotency-Key": "key-race"}, {})

    # The first execution has a short deadline (200 ms) and blocks in the
    # core. The duplicate arrives inside the deadline window: its conditional
    # write fails (the record is not yet stale) → the wait loop starts. When
    # the deadline passes during the wait, the loop must see the stranded
    # record and re-invoke. (If the machine is slow enough that the deadline
    # already passed before the duplicate's write, the write succeeds
    # directly — either path must re-invoke, never 503.)
    holder = threading.Thread(
        target=lambda: gateway.execute(event, _DeadlineContext(200), request)
    )
    holder.start()
    assert started.wait(timeout=5), "first execution did not start"

    result = gateway.execute(event, FakeLambdaContext(), request)
    assert result["statusCode"] == 201
    assert counter[0] == 2

    release.set()
    holder.join(timeout=5)


def test_gateway_falls_back_to_invocation_context_for_seam_callers(
    moto_table: str,
) -> None:
    """test-1 regression (the production path): the hub's invoke seam calls
    ``gateway.execute({}, None, request)`` — it sits below the handler's
    parsed-request core and has no Lambda context. The gateway must fall back
    to the invocation context ``tmf_handler`` stamped, so the record carries
    ``in_progress_expiry`` and a killed invocation self-heals on re-dispatch.
    Without the fallback the record is stranded with no expiry — the exact
    §10.14 failure (every same-key re-dispatch blocked)."""
    counter = [0]
    started = threading.Event()
    release = threading.Event()

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        if counter[0] == 1:
            started.set()
            release.wait(timeout=5)
        return {
            "statusCode": 200,
            "body": json.dumps({"n": counter[0]}),
            "headers": {},
        }

    gateway = _gateway(core)
    event = _api_event(headers={"Idempotency-Key": "key-seam"}, body={})
    request = _request({"Idempotency-Key": "key-seam"}, {})

    def holder() -> None:
        # The seam caller runs inside a handler invocation: the contextvar is
        # stamped, but the seam itself passes None as the context.
        with use_lambda_context(_DeadlineContext(100)):
            gateway.execute(event, None, request)

    thread = threading.Thread(target=holder)
    thread.start()
    assert started.wait(timeout=5), "first execution did not start"
    # Past the first invocation's deadline: the record is stranded.
    time.sleep(0.3)

    # The sweeper's same-key re-dispatch must re-invoke, not 503 — which
    # requires the stranded record to carry the (passed) in-progress expiry.
    result = gateway.execute(event, FakeLambdaContext(), request)
    assert result["statusCode"] == 200
    assert counter[0] == 2

    release.set()
    thread.join(timeout=5)


# --------------------------------------------------------------------------
# TM-01 binding (task 3.5): the verified-caller contextvar wins
# --------------------------------------------------------------------------


def test_resolve_principal_prefers_the_verified_caller() -> None:
    from galaxy_common.auth import Caller, use_caller

    with use_caller(Caller(kind="user", subject="user-a", roles=())):
        assert resolve_principal({}) == "user-a"
    with use_caller(Caller(kind="client", subject="client-m2m", roles=())):
        # M2M: sub == client_id, used as-is.
        assert resolve_principal({}) == "client-m2m"
    # No verified caller: the gateway-authorizer claims fallback still works,
    # then "anonymous".
    assert (
        resolve_principal(
            {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": "u-9"}}}}}
        )
        == "u-9"
    )
    assert resolve_principal({}) == "anonymous"


def test_two_callers_same_idempotency_key_get_different_effective_keys() -> None:
    """TM-01/T-22: caller B presenting the same Idempotency-Key as caller A
    gets an independent record (different effective key)."""
    from galaxy_common.auth import Caller, use_caller

    event: dict[str, Any] = {}
    with use_caller(Caller(kind="user", subject="user-a", roles=())):
        principal_a = resolve_principal(event)
    with use_caller(Caller(kind="user", subject="user-b", roles=())):
        principal_b = resolve_principal(event)

    key_a = build_effective_key("role", principal_a, "shared-key")
    key_b = build_effective_key("role", principal_b, "shared-key")
    assert key_a != key_b
    assert key_a.startswith("role#user-a#")
    assert key_b.startswith("role#user-b#")
