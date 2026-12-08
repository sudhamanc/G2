"""Unit tests for ``interactions.py`` and ``sync_runs.py`` (task 4.4).

The recording gate (PM → 403, no row), the duplicate-key replay, the
per-party/per-order retrieval, the refresh idempotency (one sync run per key)
and the non-admin trigger 403.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import ADMIN, ORDER_OPERATIONS, PM
from galaxy_common.testing import make_api_event

from party_account import deps, interactions, sync_runs

EXTENSION_BASE = "/galaxy/party-account/v1"


def _post(
    path: str, body: Any, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method="POST", path=path, headers=headers or {}, body=json.dumps(body)
    )


def _get(path: str, query: str = "") -> dict[str, Any]:
    return make_api_event(method="GET", path=path, query_string=query)


# --------------------------------------------------------------------------
# createPartyInteraction — the recording gate
# --------------------------------------------------------------------------


def test_interaction_recorded_with_order_linked(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {
                "partyExternalId": "p-3",
                "orderId": "po-5",
                "type": "query",
                "content": "Where is the install?",
            },
            {"Idempotency-Key": "key-3"},
        ),
        None,
    )
    assert response["statusCode"] == 201
    body = json.loads(response["body"])
    assert body["@type"] == "PartyInteraction"
    assert body["partyExternalId"] == "p-3"
    assert body["orderId"] == "po-5"
    assert body["type"] == "query"
    assert body["content"] == "Where is the install?"
    # The row exists in party_interaction.
    rows = dsql.tables["party_interaction"]
    assert len(rows) == 1
    assert rows[0]["party_external_id"] == "p-3"
    assert rows[0]["order_id"] == "po-5"


def test_interaction_without_order_omits_orderId(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """test-1: an interaction not linked to an order **omits** ``orderId`` —
    the contract declares it a non-nullable string, so emitting ``null``
    would violate the schema (Schemathesis ST108)."""
    as_caller(ADMIN)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"partyExternalId": "p-3", "type": "note", "content": "hello"},
            {"Idempotency-Key": "key-3b"},
        ),
        None,
    )
    assert response["statusCode"] == 201
    body = json.loads(response["body"])
    assert "orderId" not in body, "an absent optional attribute is omitted, not null"


def test_pm_recording_is_403_and_no_row_recorded(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """The recording gate: a PM (no order-operations role) is denied; no
    interaction is recorded."""
    as_caller(PM)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"partyExternalId": "p-3", "type": "note", "content": "hello"},
            {"Idempotency-Key": "key-4"},
        ),
        None,
    )
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["reason"] == "Forbidden"
    assert "party_interaction" not in dsql.tables


def test_admin_recording_allowed(as_caller: Any, vp: Any, dsql: Any) -> None:
    as_caller(ADMIN)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"partyExternalId": "p-3", "type": "note", "content": "hello"},
            {"Idempotency-Key": "key-5"},
        ),
        None,
    )
    assert response["statusCode"] == 201


def test_unknown_interaction_type_is_400(as_caller: Any, vp: Any, dsql: Any) -> None:
    as_caller(ADMIN)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"partyExternalId": "p-3", "type": "sms", "content": "hello"},
            {"Idempotency-Key": "key-6"},
        ),
        None,
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "party_interaction" not in dsql.tables


def test_missing_party_reference_is_400(as_caller: Any, vp: Any, dsql: Any) -> None:
    as_caller(ADMIN)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"type": "note", "content": "hello"},
            {"Idempotency-Key": "key-7"},
        ),
        None,
    )
    assert response["statusCode"] == 400


def test_duplicate_interaction_key_is_idempotent(
    as_caller: Any, vp: Any, dsql: Any, moto_table: Any
) -> None:
    """Duplicate submission → the original result; exactly one interaction."""
    as_caller(ADMIN)
    body = {"partyExternalId": "p-3", "type": "call", "content": "ring"}
    first = interactions.create_party_interaction_handler(
        _post(f"{EXTENSION_BASE}/partyInteraction", body, {"Idempotency-Key": "key-8"}),
        None,
    )
    assert first["statusCode"] == 201
    second = interactions.create_party_interaction_handler(
        _post(f"{EXTENSION_BASE}/partyInteraction", body, {"Idempotency-Key": "key-8"}),
        None,
    )
    assert second["statusCode"] == 201
    assert json.loads(second["body"]) == json.loads(first["body"])
    assert len(dsql.tables["party_interaction"]) == 1


def test_missing_idempotency_key_is_400(as_caller: Any, vp: Any) -> None:
    as_caller(ADMIN)
    response = interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {"partyExternalId": "p-3", "type": "note", "content": "hello"},
        ),
        None,
    )
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["reason"] == "MissingIdempotencyKey"


# --------------------------------------------------------------------------
# listPartyInteraction — per-party / per-order retrieval
# --------------------------------------------------------------------------


def test_interaction_retrievable_by_party_and_by_order(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    as_caller(ADMIN)
    interactions.create_party_interaction_handler(
        _post(
            f"{EXTENSION_BASE}/partyInteraction",
            {
                "partyExternalId": "p-3",
                "orderId": "po-5",
                "type": "query",
                "content": "q",
            },
            {"Idempotency-Key": "key-9"},
        ),
        None,
    )
    # By party.
    response = interactions.list_party_interaction_handler(
        _get(f"{EXTENSION_BASE}/partyInteraction", "partyExternalId=p-3"), None
    )
    assert response["statusCode"] == 200
    assert response["headers"]["x-total-count"] == "1"
    body = json.loads(response["body"])
    assert body[0]["orderId"] == "po-5"
    # By order.
    response = interactions.list_party_interaction_handler(
        _get(f"{EXTENSION_BASE}/partyInteraction", "orderId=po-5"), None
    )
    assert response["headers"]["x-total-count"] == "1"
    # Neither filter.
    response = interactions.list_party_interaction_handler(
        _get(f"{EXTENSION_BASE}/partyInteraction"), None
    )
    assert response["headers"]["x-total-count"] == "1"


def test_empty_interaction_filter_is_400(as_caller: Any, vp: Any, dsql: Any) -> None:
    """test-2: ``?orderId=`` / ``?partyExternalId=`` (empty, violating the
    contract ``minLength: 1``) are rejected 400, never accepted as 200."""
    as_caller(ADMIN)
    for query in ("orderId=", "partyExternalId="):
        response = interactions.list_party_interaction_handler(
            _get(f"{EXTENSION_BASE}/partyInteraction", query), None
        )
        assert response["statusCode"] == 400, f"?{query} must be rejected"
        body = json.loads(response["body"])
        assert body["reason"] == "InvalidInput"


def test_interaction_list_fields_and_paging(as_caller: Any, vp: Any, dsql: Any) -> None:
    as_caller(ADMIN)
    for index in range(3):
        interactions.create_party_interaction_handler(
            _post(
                f"{EXTENSION_BASE}/partyInteraction",
                {"partyExternalId": "p-3", "type": "note", "content": f"n{index}"},
                {"Idempotency-Key": f"key-1{index}"},
            ),
            None,
        )
    response = interactions.list_party_interaction_handler(
        _get(f"{EXTENSION_BASE}/partyInteraction", "offset=0&limit=2&fields=type"),
        None,
    )
    assert response["headers"]["x-total-count"] == "3"
    assert response["headers"]["x-result-count"] == "2"
    body = json.loads(response["body"])
    assert set(body[0]) == {"id", "href", "@type", "type"}


# --------------------------------------------------------------------------
# triggerSyncRun — admin gate + idempotency + synchronous run
# --------------------------------------------------------------------------


class FakeSource:
    def __init__(self) -> None:
        self.calls = 0

    def list_customers(self) -> list[dict[str, Any]]:
        self.calls += 1
        return []

    def list_party_roles(self) -> list[dict[str, Any]]:
        return []

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> FakeSource:
    client = FakeSource()
    monkeypatch.setattr(deps, "_source_client", client)
    return client


def test_non_admin_trigger_is_403_and_no_sync_run_started(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource
) -> None:
    as_caller(PM)
    response = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-20"}), None
    )
    assert response["statusCode"] == 403
    assert "party_sync_run" not in dsql.tables
    assert source.calls == 0


def test_admin_trigger_runs_sync_synchronously_and_returns_record(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource
) -> None:
    as_caller(ADMIN)
    response = sync_runs.create_sync_run_handler(
        _post(
            f"{EXTENSION_BASE}/syncRun", {"scope": "all"}, {"Idempotency-Key": "key-21"}
        ),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["@type"] == "SyncRun"
    assert body["trigger"] == "onDemand"
    assert body["scope"] == "all"
    assert body["status"] == "completed"
    # test-1: a completed run omits the failure ``reason`` (the contract
    # declares it a non-nullable string — no nulls).
    assert "reason" not in body
    # The sync ran synchronously within the request.
    assert source.calls == 1
    run = dsql.tables["party_sync_run"][0]
    assert run["status"] == "completed"
    assert run["finished_at"] is not None


def test_failed_source_returns_the_failed_record_with_200(
    as_caller: Any, vp: Any, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed source returns the failed sync-run record with 200 (the
    ledger records the failure; it is not an API error)."""
    from party_account.source_client import SourceUnavailableError

    class DownSource:
        def list_customers(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_party_roles(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_billing_accounts(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

    monkeypatch.setattr(deps, "_source_client", DownSource())
    as_caller(ADMIN)
    response = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-22"}), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["status"] == "failed"
    assert body["reason"] == "SourceOfTruthUnavailable"


def test_duplicate_trigger_key_runs_one_sync(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource, moto_table: Any
) -> None:
    """Duplicate refresh trigger → the original result; exactly one sync run."""
    as_caller(ADMIN)
    first = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-23"}), None
    )
    assert first["statusCode"] == 200
    second = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-23"}), None
    )
    assert second["statusCode"] == 200
    assert json.loads(second["body"]) == json.loads(first["body"])
    assert len(dsql.tables["party_sync_run"]) == 1
    assert source.calls == 1


def test_missing_idempotency_key_on_trigger_is_400(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource
) -> None:
    as_caller(ADMIN)
    response = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}), None
    )
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["reason"] == "MissingIdempotencyKey"
    assert source.calls == 0


# --------------------------------------------------------------------------
# listSyncRun / getSyncRun — operational records
# --------------------------------------------------------------------------


def test_list_sync_runs_filters(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource
) -> None:
    as_caller(ADMIN)
    sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-24"}), None
    )
    response = sync_runs.list_sync_run_handler(
        _get(f"{EXTENSION_BASE}/syncRun", "trigger=onDemand&status=completed"), None
    )
    assert response["statusCode"] == 200
    assert response["headers"]["x-total-count"] == "1"
    # Invalid filter value → 400.
    response = sync_runs.list_sync_run_handler(
        _get(f"{EXTENSION_BASE}/syncRun", "trigger=hourly"), None
    )
    assert response["statusCode"] == 400


def test_get_sync_run_by_id(
    as_caller: Any, vp: Any, dsql: Any, source: FakeSource
) -> None:
    as_caller(ADMIN)
    created = sync_runs.create_sync_run_handler(
        _post(f"{EXTENSION_BASE}/syncRun", {}, {"Idempotency-Key": "key-25"}), None
    )
    run_id = json.loads(created["body"])["id"]
    response = sync_runs.get_sync_run_handler(
        _get(f"{EXTENSION_BASE}/syncRun/{run_id}"), None
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["id"] == run_id
    # Unknown id → 404 naming it.
    response = sync_runs.get_sync_run_handler(
        _get(f"{EXTENSION_BASE}/syncRun/{run_id}-nope"), None
    )
    assert response["statusCode"] == 404
