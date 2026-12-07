"""Unit tests for ``resolution.py`` (task 4.3).

The resolved/unresolvable outcomes, the PM row-filter (cross-customer
reference reported ``notFound``, no name/existence leak — TM-PA-02), the
malformed-reference 400 and the idempotent replay.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, M2M, PM
from galaxy_common.testing import make_api_event

from party_account import resolution, router

SYSTEM = "party-simulator"
EXTENSION_BASE = "/galaxy/party-account/v1"


def _role_row(external_id: str, customer_external_id: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"role-{external_id}",
        "role": "siteContact",
        "customer_external_id": customer_external_id,
        "attributes": {},
        "status": "active",
        "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
        "created_at": datetime(2026, 12, 6, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 6, tzinfo=UTC),
    }


def _account_row(external_id: str, customer_external_id: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"acct-{external_id}",
        "account_type": "billing",
        "state": "active",
        "customer_external_id": customer_external_id,
        "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
        "created_at": datetime(2026, 12, 6, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 6, tzinfo=UTC),
    }


@pytest.fixture
def seeded(dsql: Any) -> dict[str, Any]:
    role_a = _role_row("r-a", "customer-a")
    account_a = _account_row("ba-77", "customer-a")
    dsql.seed("party_role", [role_a])
    dsql.seed("party_account", [account_a])
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": PM.subject, "customer_key": "customer-a"}],
    )
    return {"role_a": role_a, "account_a": account_a}


def _post(
    path: str, body: Any, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method="POST", path=path, headers=headers or {}, body=json.dumps(body)
    )


def _get(path: str) -> dict[str, Any]:
    return make_api_event(method="GET", path=path)


# --------------------------------------------------------------------------
# Resolved / unresolvable outcomes (nothing invented)
# --------------------------------------------------------------------------


def test_resolves_one_party_and_one_billing_account(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {
                "relatedParty": [{"role": "customer", "externalId": "r-a"}],
                "billingAccount": {"externalId": "ba-77"},
            },
            {"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body["resolved"]) == 2
    assert body["unresolvable"] == []
    by_type = {item["@type"]: item for item in body["resolved"]}
    assert by_type["PartyRole"]["externalId"] == "r-a"
    assert by_type["PartyRole"]["systemOfRecord"] == SYSTEM
    assert by_type["Account"]["externalId"] == "ba-77"
    assert by_type["Account"]["name"] == "acct-ba-77"
    assert by_type["Account"]["lastSyncedAt"]


def test_unresolvable_references_are_reported_not_guessed(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {
                "relatedParty": [{"externalId": "r-unknown"}],
                "billingAccount": {"externalId": "ba-999"},
            },
            {"Idempotency-Key": "key-2"},
        ),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["resolved"] == []
    assert len(body["unresolvable"]) == 2
    reasons = {
        item["reference"]["externalId"]: item["reason"] for item in body["unresolvable"]
    }
    assert reasons == {"r-unknown": "notFound", "ba-999": "notFound"}
    # The submitted reference is echoed back as submitted.
    for item in body["unresolvable"]:
        assert item["reference"]["externalId"]


def test_ambiguous_reference_is_reported_ambiguous(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """More than one match across systems of record → ambiguous."""
    role_x = _role_row("r-dup", "customer-a")
    role_y = _role_row("r-dup", "customer-a")
    role_y["system_of_record"] = "another-system"
    dsql.seed("party_role", [role_x, role_y])
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"relatedParty": [{"externalId": "r-dup"}]},
            {"Idempotency-Key": "key-3"},
        ),
        None,
    )
    body = json.loads(response["body"])
    assert body["resolved"] == []
    assert body["unresolvable"][0]["reason"] == "ambiguous"


def test_resolution_is_a_pure_read_nothing_written(
    as_caller: Any, vp: Any, seeded: Any, dsql: Any
) -> None:
    """D5: the resolution writes nothing — no outbox row, no sync run."""
    as_caller(ADMIN)
    resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"billingAccount": {"externalId": "ba-77"}},
            {"Idempotency-Key": "key-4"},
        ),
        None,
    )
    assert "party_account_outbox" not in dsql.tables
    assert "party_sync_run" not in dsql.tables


# --------------------------------------------------------------------------
# TM-PA-02: the PM row-filter on the sync REST path
# --------------------------------------------------------------------------


def test_pm_resolving_an_unassigned_customer_reference_gets_not_found(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """A reference of an unassigned customer is reported notFound,
    indistinguishable from unknown — no name/existence leak (TM-PA-02)."""
    role_b = _role_row("r-b", "customer-b")  # exists, but customer-b is unassigned
    dsql.seed("party_role", [role_b])
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": PM.subject, "customer_key": "customer-a"}],
    )
    as_caller(PM)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"relatedParty": [{"externalId": "r-b"}]},
            {"Idempotency-Key": "key-5"},
        ),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["resolved"] == []
    assert body["unresolvable"][0]["reason"] == "notFound"
    # No name/existence leak: the row's name never appears in the response.
    assert "role-r-b" not in response["body"]


def test_pm_resolving_an_assigned_customer_reference_is_allowed(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(PM)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"relatedParty": [{"externalId": "r-a"}]},
            {"Idempotency-Key": "key-6"},
        ),
        None,
    )
    body = json.loads(response["body"])
    assert len(body["resolved"]) == 1


def test_m2m_path_is_not_row_filtered(as_caller: Any, vp: Any, dsql: Any) -> None:
    """The async/M2M path is not row-filtered (they see all)."""
    role_b = _role_row("r-b", "customer-b")
    dsql.seed("party_role", [role_b])
    as_caller(M2M)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"relatedParty": [{"externalId": "r-b"}]},
            {"Idempotency-Key": "key-7"},
        ),
        None,
    )
    body = json.loads(response["body"])
    assert len(body["resolved"]) == 1


# --------------------------------------------------------------------------
# Malformed reference → 400 naming the offending reference
# --------------------------------------------------------------------------


def test_malformed_reference_is_400_naming_it(as_caller: Any, vp: Any) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"relatedParty": [{"role": "customer"}]},  # missing externalId
            {"Idempotency-Key": "key-8"},
        ),
        None,
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "externalId" in body["message"]


def test_unknown_key_is_400_closed_payload(as_caller: Any, vp: Any) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"billingAccount": {"externalId": "ba-77"}, "bogus": True},
            {"Idempotency-Key": "key-9"},
        ),
        None,
    )
    assert response["statusCode"] == 400


def test_missing_body_is_400(as_caller: Any, vp: Any) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        make_api_event(
            method="POST",
            path=f"{EXTENSION_BASE}/resolvePartyContext",
            headers={"Idempotency-Key": "key-10"},
        ),
        None,
    )
    assert response["statusCode"] == 400


# --------------------------------------------------------------------------
# Idempotent replay (the gateway)
# --------------------------------------------------------------------------


def test_duplicate_resolution_key_returns_the_original_result(
    as_caller: Any, vp: Any, seeded: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    body = {
        "relatedParty": [{"externalId": "r-a"}],
        "billingAccount": {"externalId": "ba-77"},
    }
    first = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext", body, {"Idempotency-Key": "key-11"}
        ),
        None,
    )
    assert first["statusCode"] == 200
    second = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext", body, {"Idempotency-Key": "key-11"}
        ),
        None,
    )
    assert second["statusCode"] == 200
    assert json.loads(second["body"]) == json.loads(first["body"])


def test_missing_idempotency_key_is_400(as_caller: Any, vp: Any, seeded: Any) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_party_context_handler(
        _post(
            f"{EXTENSION_BASE}/resolvePartyContext",
            {"billingAccount": {"externalId": "ba-77"}},
        ),
        None,
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "MissingIdempotencyKey"


# --------------------------------------------------------------------------
# resolveReferenceByExternalId (TM-PA-01 per-item gate)
# --------------------------------------------------------------------------


def test_resolve_reference_by_external_id_admin(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/account/ba-77"), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["@type"] == "Account"
    assert body["externalId"][0]["owner"] == SYSTEM


def test_resolve_reference_pm_assigned_allowed_pm_unassigned_403(
    as_caller: Any, vp: Any, seeded: Any, dsql: Any
) -> None:
    role_b = _role_row("r-b", "customer-b")
    dsql.seed("party_role", [role_b])
    # Assigned: allowed.
    as_caller(PM)
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/partyRole/r-a"), None
    )
    assert response["statusCode"] == 200
    # Unassigned: 403 with no item data (TM-PA-01).
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/partyRole/r-b"), None
    )
    assert response["statusCode"] == 403
    assert "role-r-b" not in response["body"]


def test_resolve_reference_product_ordering_m2m_allowed(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    from conftest import PRODUCT_ORDERING_M2M

    as_caller(PRODUCT_ORDERING_M2M)
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/account/ba-77"), None
    )
    assert response["statusCode"] == 200


def test_resolve_reference_unknown_external_id_is_404_naming_it(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/account/ba-999"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert "ba-999" in body["message"]


def test_resolve_reference_ambiguous_across_systems_of_record_is_409(
    as_caller: Any, vp: Any, seeded: Any, dsql: Any
) -> None:
    # CR-2: the same external id projected under two systems of record is a
    # state the design allows — the direct lookup reports it ambiguous (409),
    # mirroring resolvePartyContext's ``ambiguous`` outcome; no row is ever
    # picked arbitrarily.
    as_caller(ADMIN)
    dsql.seed(
        "party_role",
        [
            {
                **_role_row("r-a", "customer-a"),
                "id": str(uuid.uuid4()),
                "system_of_record": "second-source-of-truth",
            }
        ],
    )
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/partyRole/r-a"), None
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert "ambiguous" in body["message"]


def test_resolve_reference_unknown_resource_type_is_404(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = resolution.resolve_reference_by_external_id_handler(
        _get(f"{EXTENSION_BASE}/reference/site/ext-1"), None
    )
    assert response["statusCode"] == 404


def test_router_dispatches_the_extension_routes() -> None:
    assert (
        router._match_handler(f"{EXTENSION_BASE}/resolvePartyContext", "POST")
        is resolution.resolve_party_context_handler
    )
    assert (
        router._match_handler(f"{EXTENSION_BASE}/reference/customer/x", "GET")
        is resolution.resolve_reference_by_external_id_handler
    )
