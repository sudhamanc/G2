"""Threat-model code-stage carry-forward verifications (task 10.3, test-engineer).

Executes the three carry-forward notes from ``factory/threat-model.md`` §7:

(a) principal-claim extraction reads only the verified authorizer context
    (``$context.authorizer.jwt.claims``) and the ``"anonymous"`` fallback
    cannot be spoofed via a caller-writable header;
(b) ``assert_no_secrets`` runs on the stored body *inside* the decorated
    function before persistence and is fail-closed in both directions
    (blocks secrets; the false-positive trade-off is documented, not silent).

Note (c) — grepping service code for ``galaxy_common.testing`` imports and
request-derived ``invoke_async`` targets — is a repository check recorded in
``factory/test-report.md``, not a pytest case.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import boto3
import pytest
from moto import mock_aws

from galaxy_common.idempotency import (
    IdempotencyGateway,
    IdempotencySpec,
    resolve_principal,
)
from galaxy_common.secrets import SecretLeakError, assert_no_secrets

TABLE = "galaxy-idempotency-carryforward-test"
SECRET_40 = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # 40-char base64 (TM-03)


class FakeLambdaContext:
    function_name = "carryforward-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


@pytest.fixture
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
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


# ---------------------------------------------------------------------------
# (a) Principal extraction: verified claims only; anonymous not spoofable
# ---------------------------------------------------------------------------


def test_carryforward_a_anonymous_fallback_not_spoofable_via_headers() -> None:
    """A request carrying spoofing headers plus NO authorizer context resolves
    to ``anonymous`` — the fallback cannot be lifted by caller-writable input."""
    spoofing_headers = {
        "x-principal": "attacker",
        "x-user-id": "attacker",
        "x-cognito-identity-id": "attacker",
        "x-amz-cognito-identity": "attacker",
        "authorization": "Bearer attacker-token",
        "sub": "attacker",  # even a bare "sub" header is ignored
        "client_id": "attacker",
    }
    event: dict[str, Any] = {
        "version": "2.0",
        "headers": spoofing_headers,
        "requestContext": {"http": {"method": "POST", "path": "/test"}},
        "isBase64Encoded": False,
    }
    assert resolve_principal(event) == "anonymous"


def test_carryforward_a_verified_claims_win_over_spoofing_headers() -> None:
    """When verified authorizer claims exist, they are the principal — spoofing
    headers change nothing."""
    event: dict[str, Any] = {
        "version": "2.0",
        "headers": {"x-principal": "attacker", "sub": "attacker"},
        "requestContext": {
            "http": {"method": "POST", "path": "/test"},
            "authorizer": {"jwt": {"claims": {"sub": "real-user"}}},
        },
        "isBase64Encoded": False,
    }
    assert resolve_principal(event) == "real-user"


def test_carryforward_a_claims_read_only_from_authorizer_context() -> None:
    """Claims are read only from ``requestContext.authorizer.jwt.claims`` —
    a top-level ``claims`` or header-shaped lookalike is not consulted."""
    # Top-level claims (not the authorizer context) -> anonymous.
    assert (
        resolve_principal({"claims": {"sub": "u-1"}, "requestContext": {}})
        == "anonymous"
    )
    # Authorizer context without jwt -> anonymous.
    assert resolve_principal({"requestContext": {"authorizer": {}}}) == "anonymous"
    # Verified context wins (sub over client_id; JSON-string claims handled).
    assert (
        resolve_principal(
            {
                "requestContext": {
                    "authorizer": {
                        "jwt": {
                            "claims": json.dumps({"sub": "u-9", "client_id": "c-9"})
                        }
                    }
                }
            }
        )
        == "u-9"
    )


# ---------------------------------------------------------------------------
# (b) Secret guard on stored bodies: fail-closed, both directions
# ---------------------------------------------------------------------------


def _gateway(core: Any) -> IdempotencyGateway:
    from aws_lambda_powertools.utilities.idempotency import DynamoDBPersistenceLayer

    return IdempotencyGateway(
        "carryforward-handler",
        IdempotencySpec(
            natural_key=lambda r: (getattr(r, "json", None) or {}).get("externalId")
        ),
        core,
        persistence=DynamoDBPersistenceLayer(
            table_name=os.environ["IDEMPOTENCY_TABLE_NAME"]
        ),
        sleep=lambda _s: time.sleep(0.01),
    )


class _Request:
    def __init__(self, headers: dict[str, str], body: dict[str, Any]) -> None:
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.json = body


def _event(headers: dict[str, str]) -> dict[str, Any]:
    return {
        "version": "2.0",
        "headers": {k.lower(): v for k, v in headers.items()},
        "requestContext": {"http": {"method": "POST", "path": "/test"}},
        "isBase64Encoded": False,
        "body": "{}",
    }


def test_carryforward_b_secret_guard_blocks_before_persistence(
    moto_table: str,
) -> None:
    """Direction 1 (blocks secrets): a secret-shaped body raises inside the
    decorated function BEFORE persistence — nothing is stored, the key is not
    consumed, and a retry re-executes."""
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 200,
            "body": json.dumps({"credential": SECRET_40}),
            "headers": {},
        }

    gateway = _gateway(core)
    event = _event({"Idempotency-Key": "key-cf-secret"})
    request = _Request({"Idempotency-Key": "key-cf-secret"}, {})

    with pytest.raises(SecretLeakError):
        gateway.execute(event, FakeLambdaContext(), request)

    # Nothing persisted (the guard ran before the store write).
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # Key not consumed: a retry re-executes (and blocks again).
    with pytest.raises(SecretLeakError):
        gateway.execute(event, FakeLambdaContext(), request)
    assert counter[0] == 2


def test_carryforward_b_clean_body_persists_and_replays(moto_table: str) -> None:
    """The guard does not block clean bodies: they persist and replay (the
    guard is a backstop, not a blanket rejection)."""
    counter = [0]

    def core(event: dict[str, Any]) -> dict[str, Any]:
        counter[0] += 1
        return {
            "statusCode": 201,
            "body": json.dumps({"id": "order-1", "state": "accepted"}),
            "headers": {},
        }

    gateway = _gateway(core)
    event = _event({"Idempotency-Key": "key-cf-clean"})
    request = _Request({"Idempotency-Key": "key-cf-clean"}, {})

    first = gateway.execute(event, FakeLambdaContext(), request)
    second = gateway.execute(event, FakeLambdaContext(), request)

    assert counter[0] == 1
    assert first == second
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert len(items) == 1  # exactly one stored record


def test_carryforward_b_false_positive_tradeoff_documented_not_silent() -> None:
    """Direction 2 (documented trade-off): the broad 40-char pattern also
    blocks legitimate 40-char tokens — asserted explicitly so the fail-closed
    trade-off (HLD Risks / TM-03) is recorded behaviour, not an accident.
    Shorter tokens are not blocked by this pattern."""
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"value": "a" * 40})
    assert_no_secrets({"value": "a" * 39})
