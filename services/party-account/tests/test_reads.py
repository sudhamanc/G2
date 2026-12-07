"""Unit tests for the read handlers + the router (tasks 4.1/4.2).

Paging/headers/``fields=``, the collection row-filter (PM sees only assigned),
the per-item 403-no-data branch, the M2M pass, the 404-naming-the-id path, the
router dispatch of all 13 operations and the 401 TMF shape.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, PM, PRODUCT_ORDERING_M2M
from galaxy_common.testing import make_api_event

from party_account import deps, reads, router

SYSTEM = "party-simulator"
CUSTOMER_BASE = "/tmf-api/customerManagement/v5"
PARTY_ROLE_BASE = "/tmf-api/partyManagement/v5"
ACCOUNT_BASE = "/tmf-api/accountManagement/v5"
EXTENSION_BASE = "/galaxy/party-account/v1"


def _customer_row(external_id: str, name: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": name,
        "description": None,
        "status": "active",
        "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
        "created_at": datetime(2026, 12, 6, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 6, tzinfo=UTC),
    }


def _role_row(external_id: str, customer_external_id: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"role-{external_id}",
        "role": "siteContact",
        "customer_external_id": customer_external_id,
        "attributes": {"email": "a@b.c"},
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
    """Two customers (A/B), one party role and one account each."""
    customer_a = _customer_row("customer-a", "A Corp")
    customer_b = _customer_row("customer-b", "B Corp")
    role_a = _role_row("r-a", "customer-a")
    role_b = _role_row("r-b", "customer-b")
    account_a = _account_row("ba-a", "customer-a")
    account_b = _account_row("ba-b", "customer-b")
    dsql.seed("party_customer", [customer_a, customer_b])
    dsql.seed("party_role", [role_a, role_b])
    dsql.seed("party_account", [account_a, account_b])
    # The PM is assigned to customer-a only (identity_customer_assignment).
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": PM.subject, "customer_key": "customer-a"}],
    )
    return {
        "customer_a": customer_a,
        "customer_b": customer_b,
        "role_a": role_a,
        "role_b": role_b,
        "account_a": account_a,
        "account_b": account_b,
    }


def _get(
    path: str, query: str = "", headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(method="GET", path=path, query_string=query, headers=headers)


# --------------------------------------------------------------------------
# 4.1 — router dispatch of all 13 operations + the 401 shape
# --------------------------------------------------------------------------


def test_router_dispatches_all_thirteen_operations() -> None:
    routes = [
        ("GET", f"{CUSTOMER_BASE}/customer", reads.list_customer_handler),
        ("GET", f"{CUSTOMER_BASE}/customer/{uuid.uuid4()}", reads.get_customer_handler),
        ("GET", f"{PARTY_ROLE_BASE}/partyRole", reads.list_party_role_handler),
        (
            "GET",
            f"{PARTY_ROLE_BASE}/partyRole/{uuid.uuid4()}",
            reads.get_party_role_handler,
        ),
        ("GET", f"{ACCOUNT_BASE}/account", reads.list_account_handler),
        ("GET", f"{ACCOUNT_BASE}/account/{uuid.uuid4()}", reads.get_account_handler),
        (
            "GET",
            f"{EXTENSION_BASE}/reference/customer/ext-cust-9",
            None,  # resolved below via the module attribute
        ),
        ("POST", f"{EXTENSION_BASE}/resolvePartyContext", None),
        ("GET", f"{EXTENSION_BASE}/partyInteraction", None),
        ("POST", f"{EXTENSION_BASE}/partyInteraction", None),
        ("GET", f"{EXTENSION_BASE}/syncRun", None),
        ("POST", f"{EXTENSION_BASE}/syncRun", None),
        ("GET", f"{EXTENSION_BASE}/syncRun/{uuid.uuid4()}", None),
    ]
    from party_account import interactions, resolution, sync_runs

    expected = [
        reads.list_customer_handler,
        reads.get_customer_handler,
        reads.list_party_role_handler,
        reads.get_party_role_handler,
        reads.list_account_handler,
        reads.get_account_handler,
        resolution.resolve_reference_by_external_id_handler,
        resolution.resolve_party_context_handler,
        interactions.list_party_interaction_handler,
        interactions.create_party_interaction_handler,
        sync_runs.list_sync_run_handler,
        sync_runs.create_sync_run_handler,
        sync_runs.get_sync_run_handler,
    ]
    for (method, path, _), handler in zip(routes, expected, strict=True):
        assert router._match_handler(path, method) is handler, f"{method} {path}"


def test_router_answers_unknown_route_with_tmf_404() -> None:
    response = router.handler(_get("/tmf-api/customerManagement/v5/unknown"), None)
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert response["headers"]["x-correlation-id"]


def test_unauthenticated_lookup_is_rejected_with_tmf_401(as_caller: Any) -> None:
    """No token → 401 TMF-shaped, no reference data returned."""
    as_caller(None)
    # The fake authenticate returns None (no caller set); the real factory
    # raises on a missing token. Drive the handler factory directly with a
    # missing Authorization header through the real authenticate path is
    # covered in py-common; here we assert the handler is auth-required by
    # construction: every per-route handler was built with auth=AuthConfig.
    from party_account import config

    auth = config.auth_config()
    assert auth.issuer  # configured from the env (required-by-default)
    # A request without a caller through the wired handler: the factory's
    # authenticate raises TmfApiError(401) for a missing token — simulate by
    # calling the handler with no Authorization header and the real auth.
    import galaxy_common.handler as handler_module

    def raise_unauthorized(event: Any, cfg: Any) -> Any:
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    original = handler_module.authenticate
    handler_module.authenticate = raise_unauthorized
    try:
        response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    finally:
        handler_module.authenticate = original
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"
    # No reference data in the body.
    assert "name" not in body


# --------------------------------------------------------------------------
# 4.2 — collection reads: paging, headers, fields=, row-filter
# --------------------------------------------------------------------------


def test_customer_collection_paging_and_headers(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer", "offset=0&limit=1"), None
    )
    assert response["statusCode"] == 200
    assert response["headers"]["x-total-count"] == "2"
    assert response["headers"]["x-result-count"] == "1"
    body = json.loads(response["body"])
    assert len(body) == 1


def test_customer_collection_fields_selection(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer", "fields=name"), None
    )
    body = json.loads(response["body"])
    for item in body:
        # Identity fields always present; only the selected attribute added.
        assert set(item) == {"id", "href", "@type", "name"}


def test_customer_collection_unknown_field_is_400(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(ADMIN)
    response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer", "fields=bogus"), None
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "bogus" in body["message"]


def test_pm_collection_sees_only_assigned_customers(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    """The delivered PM row-filter: a PM sees only assigned customers' items."""
    as_caller(PM)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["customer-a"]
    # One collection decision was made.
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "PartyCollection"


def test_pm_filtering_by_unassigned_customer_is_403(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(PM)
    response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer", "externalId=customer-b"), None
    )
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["reason"] == "Forbidden"


def test_admin_sees_all_customers(as_caller: Any, vp: Any, seeded: Any) -> None:
    as_caller(ADMIN)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    body = json.loads(response["body"])
    assert len(body) == 2


def test_admin_and_m2m_may_filter_by_external_id(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    """test-3 (ICA-09): the unassigned-filter 403 applies to PMs only — an
    admin and the M2M client (no row-filter applies) may filter a collection
    by any customer's external id."""
    as_caller(ADMIN)
    response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer", "externalId=customer-b"), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["customer-b"]

    as_caller(PRODUCT_ORDERING_M2M)
    response = reads.list_party_role_handler(
        _get(f"{PARTY_ROLE_BASE}/partyRole", "customerExternalId=customer-b"), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["r-b"]


def test_empty_filter_value_is_400(as_caller: Any, vp: Any, seeded: Any) -> None:
    """test-2: every string filter declares ``minLength: 1`` — a present-but-
    empty value (``?name=``, ``?externalId=``, ``?customerExternalId=``)
    violates the contract and is rejected 400, never accepted as 200."""
    as_caller(ADMIN)
    for path, query in (
        (f"{CUSTOMER_BASE}/customer", "name="),
        (f"{CUSTOMER_BASE}/customer", "externalId="),
        (f"{PARTY_ROLE_BASE}/partyRole", "name="),
        (f"{PARTY_ROLE_BASE}/partyRole", "customerExternalId="),
        (f"{ACCOUNT_BASE}/account", "name="),
        (f"{ACCOUNT_BASE}/account", "customerExternalId="),
    ):
        # Dispatch through the matching handler for each collection.
        if path.startswith(CUSTOMER_BASE):
            handler = reads.list_customer_handler
        elif path.startswith(PARTY_ROLE_BASE):
            handler = reads.list_party_role_handler
        else:
            handler = reads.list_account_handler
        response = handler(_get(path, query), None)
        assert response["statusCode"] == 400, f"{path}?{query} must be rejected"
        body = json.loads(response["body"])
        assert body["reason"] == "InvalidInput"


def test_m2m_sees_all_customers(as_caller: Any, vp: Any, seeded: Any) -> None:
    as_caller(PRODUCT_ORDERING_M2M)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    body = json.loads(response["body"])
    assert len(body) == 2


def test_party_role_and_account_collections_row_filtered(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(PM)
    response = reads.list_party_role_handler(_get(f"{PARTY_ROLE_BASE}/partyRole"), None)
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["r-a"]
    response = reads.list_account_handler(_get(f"{ACCOUNT_BASE}/account"), None)
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["ba-a"]


# --------------------------------------------------------------------------
# 4.2 — direct-item reads: per-item gate, 403 no data, 404 naming the id
# --------------------------------------------------------------------------


def test_pm_direct_request_for_unassigned_customer_is_403_no_data(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    """TM-PA-01: an unassigned PM gets a 403 with NO item data."""
    as_caller(PM)
    customer_b_id = seeded["customer_b"]["id"]
    response = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{customer_b_id}"), None
    )
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # No item data: the name and the external id are absent.
    assert "B Corp" not in response["body"]
    assert "customer-b" not in response["body"]
    # The per-item decision carried the item's customer.
    assert vp.calls[-1]["resource"]["entityType"] == "PartyRecord"
    assert vp.calls[-1]["context"]["targetCustomer"] == {"string": "customer-b"}


def test_pm_direct_request_for_assigned_customer_is_allowed(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(PM)
    customer_a_id = seeded["customer_a"]["id"]
    response = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{customer_a_id}"), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["@type"] == "Customer"
    assert body["name"] == "A Corp"
    assert body["externalId"][0]["owner"] == SYSTEM


def test_unknown_customer_id_is_404_naming_the_id(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    as_caller(ADMIN)
    missing = str(uuid.uuid4())
    response = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{missing}"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["reason"] == "NotFound"
    assert missing in body["message"]


def test_get_party_role_and_account_per_item_gate(
    as_caller: Any, vp: Any, seeded: Any
) -> None:
    as_caller(PM)
    # Assigned: allowed.
    response = reads.get_party_role_handler(
        _get(f"{PARTY_ROLE_BASE}/partyRole/{seeded['role_a']['id']}"), None
    )
    assert response["statusCode"] == 200
    # Unassigned: 403 no data.
    response = reads.get_party_role_handler(
        _get(f"{PARTY_ROLE_BASE}/partyRole/{seeded['role_b']['id']}"), None
    )
    assert response["statusCode"] == 403
    response = reads.get_account_handler(
        _get(f"{ACCOUNT_BASE}/account/{seeded['account_b']['id']}"), None
    )
    assert response["statusCode"] == 403
    response = reads.get_account_handler(
        _get(f"{ACCOUNT_BASE}/account/{seeded['account_a']['id']}"), None
    )
    assert response["statusCode"] == 200


def test_policy_unavailable_fails_closed_503(
    as_caller: Any, dsql: Any, seeded: Any
) -> None:
    from conftest import FakePolicyClient

    client = FakePolicyClient(raises=RuntimeError("vp down"))
    deps.set_vp_client(client)
    as_caller(ADMIN)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"
