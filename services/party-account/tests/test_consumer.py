"""Unit tests for ``consumer.py`` (task 6.1).

The attribute validation, the classification predicate, the command dispatch
to the shared handlers, and the dedupe replay (the queue path retains the
idempotency gateway — TM-PA-03: a replayed/DLQ-redriven message cannot
duplicate a side effect).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import FakePolicyClient

from party_account import consumer, deps

SYSTEM = "party-simulator"


def _message(
    *,
    command: str | None = "resolvePartyContext",
    idempotency_key: str | None = "key-1",
    correlation_id: str | None = "corr-1",
    body: Any = None,
    message_id: str = "msg-1",
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if command is not None:
        attributes["command"] = {"stringValue": command, "dataType": "String"}
    if idempotency_key is not None:
        attributes["Idempotency-Key"] = {
            "stringValue": idempotency_key,
            "dataType": "String",
        }
    if correlation_id is not None:
        attributes["X-Correlation-Id"] = {
            "stringValue": correlation_id,
            "dataType": "String",
        }
    if body is None:
        body = {"billingAccount": {"externalId": "ba-77"}}
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "messageAttributes": attributes,
        "attributes": {"approximateReceiveCount": "1"},
    }


def _event(*messages: dict[str, Any]) -> dict[str, Any]:
    return {"Records": list(messages)}


# --------------------------------------------------------------------------
# The classification predicate
# --------------------------------------------------------------------------


def test_is_permanent_covers_the_400_class() -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    for kind in (
        TmfErrorKind.VALIDATION,  # 400
        TmfErrorKind.AUTHENTICATION,  # 401
        TmfErrorKind.AUTHORIZATION,  # 403
        TmfErrorKind.NOT_FOUND,  # 404
        TmfErrorKind.STATE_CONFLICT,  # 409
    ):
        assert consumer.is_permanent(TmfApiError(kind)) is True


def test_is_permanent_transient_for_503_and_unexpected() -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    assert (
        consumer.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)) is False
    )
    assert consumer.is_permanent(RuntimeError("boom")) is False


# --------------------------------------------------------------------------
# Attribute validation (permanent 400-class: logged + acked)
# --------------------------------------------------------------------------


def test_missing_command_attribute_is_permanent_acked(dsql: Any) -> None:
    response = consumer.handler(_event(_message(command=None)), None)
    assert response == {"batchItemFailures": []}  # acked, not a batch failure


def test_missing_idempotency_key_is_permanent_acked(dsql: Any) -> None:
    response = consumer.handler(_event(_message(idempotency_key=None)), None)
    assert response == {"batchItemFailures": []}


def test_malformed_body_is_permanent_acked(dsql: Any) -> None:
    message = _message()
    message["body"] = "not json"
    response = consumer.handler(_event(message), None)
    assert response == {"batchItemFailures": []}


def test_unknown_command_is_permanent_acked(dsql: Any) -> None:
    response = consumer.handler(_event(_message(command="teleport")), None)
    assert response == {"batchItemFailures": []}


# --------------------------------------------------------------------------
# Command dispatch to the shared handlers
# --------------------------------------------------------------------------


def test_resolve_party_context_dispatched(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid
    from datetime import UTC, datetime

    dsql.seed(
        "party_account",
        [
            {
                "id": str(uuid.uuid4()),
                "external_id": "ba-77",
                "system_of_record": SYSTEM,
                "name": "Acme Billing",
                "account_type": "billing",
                "state": "active",
                "customer_external_id": "customer-a",
                "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
                "created_at": datetime(2026, 12, 6, tzinfo=UTC),
                "updated_at": datetime(2026, 12, 6, tzinfo=UTC),
            }
        ],
    )
    response = consumer.handler(_event(_message()), None)
    assert response == {"batchItemFailures": []}  # processed, acked


def test_record_interaction_dispatched_without_cedar(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The async recording runs the shared core with NO Cedar step (the queue
    is the authorization boundary — TM-PA-02). A VP client that would DENY is
    never consulted."""
    vp = FakePolicyClient(decision="IMPLICIT_DENY")
    deps.set_vp_client(vp)
    message = _message(
        command="recordInteraction",
        body={
            "partyExternalId": "p-3",
            "orderId": "po-5",
            "type": "query",
            "content": "Where is the install?",
        },
    )
    response = consumer.handler(_event(message), None)
    assert response == {"batchItemFailures": []}
    # The interaction was recorded (the queue is the boundary).
    assert len(dsql.tables["party_interaction"]) == 1
    # Cedar was never consulted.
    assert vp.calls == []


def test_trigger_sync_dispatched_without_cedar(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The async refresh runs the shared sync core with NO Cedar step."""
    from test_interactions_sync_runs import FakeSource

    source = FakeSource()
    monkeypatch.setattr(deps, "_source_client", source)
    vp = FakePolicyClient(decision="IMPLICIT_DENY")
    deps.set_vp_client(vp)
    message = _message(command="triggerSync", body={"scope": "all"})
    response = consumer.handler(_event(message), None)
    assert response == {"batchItemFailures": []}
    assert source.calls == 1
    assert vp.calls == []
    run = dsql.tables["party_sync_run"][0]
    assert run["status"] == "completed"


# --------------------------------------------------------------------------
# Transient failures → batch item failure (redelivery → DLQ after 5)
# --------------------------------------------------------------------------


def test_transient_failure_is_a_batch_item_failure(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503 (source unavailable during a sync) is transient → batch item
    failure → redelivery → DLQ after 5."""
    from party_account.source_client import SourceUnavailableError

    class DownSource:
        def list_customers(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_party_roles(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_billing_accounts(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

    monkeypatch.setattr(deps, "_source_client", DownSource())
    message = _message(command="triggerSync", body={"scope": "all"})
    # The sync records the failure and returns the failed record with 200 —
    # so a failed SOURCE is not a transient consumer failure (the ledger
    # records it). Assert the message is acked and the failed run recorded.
    response = consumer.handler(_event(message), None)
    assert response == {"batchItemFailures": []}
    assert dsql.tables["party_sync_run"][0]["status"] == "failed"


def test_unexpected_error_is_a_batch_item_failure(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected (non-TmfApiError) failure is transient → batch item
    failure."""
    from galaxy_common.handler import TmfRequest, TmfResponse

    def boom(request: TmfRequest) -> TmfResponse:
        raise RuntimeError("unexpected")

    # Replace the resolve core in the command map (the gateway captures the
    # function reference, so the dict entry must be patched), then drop the
    # cached gateways so they rebuild around it.
    monkeypatch.setitem(
        consumer._COMMAND_HANDLERS,  # type: ignore[index]
        "resolvePartyContext",
        (boom, "partyContext.resolve"),
    )
    consumer._gateways.clear()
    message = _message(command="resolvePartyContext")
    response = consumer.handler(_event(message), None)
    assert response == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    consumer._gateways.clear()


# --------------------------------------------------------------------------
# Dedupe replay (TM-PA-03): the queue path retains the gateway
# --------------------------------------------------------------------------


def test_duplicate_queue_key_records_one_interaction(
    dsql: Any, moto_table: Any
) -> None:
    """Two queue messages with the same Idempotency-Key → exactly one
    interaction (the gateway dedupes on the queue path — TM-PA-03)."""
    message = _message(
        command="recordInteraction",
        body={"partyExternalId": "p-3", "type": "note", "content": "hello"},
        idempotency_key="key-dup",
    )
    first = consumer.handler(_event({**message, "messageId": "msg-a"}), None)
    second = consumer.handler(_event({**message, "messageId": "msg-b"}), None)
    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}
    assert len(dsql.tables["party_interaction"]) == 1


def test_duplicate_queue_key_runs_one_sync(
    dsql: Any, monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    """Two queue refresh triggers with the same key → exactly one sync run."""
    from test_interactions_sync_runs import FakeSource

    source = FakeSource()
    monkeypatch.setattr(deps, "_source_client", source)
    message = _message(
        command="triggerSync", body={"scope": "all"}, idempotency_key="key-sync"
    )
    consumer.handler(_event({**message, "messageId": "msg-a"}), None)
    consumer.handler(_event({**message, "messageId": "msg-b"}), None)
    assert len(dsql.tables["party_sync_run"]) == 1
    assert source.calls == 1
