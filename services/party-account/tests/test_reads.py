"""Unit tests for the read handlers + the router (tasks 4.1/4.2).

Paging/headers/``fields=``, the collection row-filter (PM sees only assigned),
the per-item 403-no-data branch, the M2M pass, the 404-naming-the-id path, the
router dispatch of all 13 operations and the 401 TMF shape.
"""

from __future__ import annotations

import inspect
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, PM, PRODUCT_ORDERING_M2M, FakePolicyClient
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

from party_account import deps, reads, router

SYSTEM = "party-simulator"
CUSTOMER_BASE = "/tmf-api/customerManagement/v5"
PARTY_ROLE_BASE = "/tmf-api/partyManagement/v5"
ACCOUNT_BASE = "/tmf-api/accountManagement/v5"
EXTENSION_BASE = "/galaxy/party-account/v1"

#: add-user-groups: pm-2 has no direct customer assignment (its coverage comes
#: only from user-group membership — spec › Group membership grants customer and
#: party data on the next request).
PM2 = Caller(kind="user", subject="user-pm2", roles=("customerProjectManager",))
#: pgm-1 holds only the programManager role and oversees pm-2.
PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))


class _ProgramManagerPolicyClient(FakePolicyClient):
    """Unit-level policy stand-in that also permits a ``programManager`` to
    read ``readPartyData`` (the delivered Cedar permits cover only
    ``customerProjectManager`` — raised on the board for ``technical-designer``).
    It exists so the handler-level test can prove the PGM supervised-union row
    filter and its shared Cedar context without conflating that question with
    the delivered policy text."""

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if (
            action.get("actionId") == "readPartyData"
            and principal.get("entityType") == "User"
        ):
            roles = self._roles(entities)
            if "programManager" in roles:
                resource_type = resource.get("entityType")
                if resource_type == "PartyCollection":
                    return "ALLOW"
                if resource_type == "PartyRecord":
                    assigned = {
                        str(entry.get("string"))
                        for entry in (context.get("assignedCustomers") or {}).get(
                            "set", []
                        )
                        if isinstance(entry, dict)
                    }
                    target = (context.get("targetCustomer") or {}).get("string")
                    return "ALLOW" if target in assigned else "IMPLICIT_DENY"
        return super()._evaluate(principal, action, resource, context, entities)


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


# --------------------------------------------------------------------------
# add-user-groups task 4.1 — shared effective coverage (direct ∪ group;
# program manager supervised union), resolved at decision time
# --------------------------------------------------------------------------


@pytest.fixture
def grouped(dsql: Any) -> dict[str, Any]:
    """Three customers (A/B/C) with one party role and account each; pm-2 has
    no direct assignment, is a member of group g-1 covering customer-b, and is
    supervised by pgm-1."""
    customer_a = _customer_row("customer-a", "A Corp")
    customer_b = _customer_row("customer-b", "B Corp")
    customer_c = _customer_row("customer-c", "C Corp")
    role_a = _role_row("r-a", "customer-a")
    role_b = _role_row("r-b", "customer-b")
    role_c = _role_row("r-c", "customer-c")
    account_a = _account_row("ba-a", "customer-a")
    account_b = _account_row("ba-b", "customer-b")
    account_c = _account_row("ba-c", "customer-c")
    dsql.seed("party_customer", [customer_a, customer_b, customer_c])
    dsql.seed("party_role", [role_a, role_b, role_c])
    dsql.seed("party_account", [account_a, account_b, account_c])
    dsql.seed_group("g-1", name="Connectivity PMs")
    dsql.seed_group_customers("g-1", ["customer-b"])
    dsql.seed_group_membership("g-1", PM2.subject)
    dsql.seed(
        "identity_program_assignment",
        [
            {
                "program_manager_user_id": PGM.subject,
                "project_manager_user_id": PM2.subject,
            }
        ],
    )
    return {
        "customer_a": customer_a,
        "customer_b": customer_b,
        "customer_c": customer_c,
        "role_a": role_a,
        "role_b": role_b,
        "role_c": role_c,
        "account_a": account_a,
        "account_b": account_b,
        "account_c": account_c,
    }


def _remove_group_membership(dsql: Any, user_id: str) -> None:
    """Administrator removes the user from every group (the membership rows)."""
    dsql.tables["identity_user_group_member"] = [
        row
        for row in dsql.tables.get("identity_user_group_member", [])
        if str(row.get("user_id")) != user_id
    ]


def test_group_member_collections_return_only_group_covered_customers(
    as_caller: Any, vp: Any, grouped: Any
) -> None:
    """Spec: Group membership grants customer and party data on the next
    request — pm-2 (no direct assignment, member of g-1 covering customer-b)
    reads only customer-b references from the customer, party-role and account
    collections."""
    as_caller(PM2)
    customer_response = reads.list_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer"), None
    )
    assert customer_response["statusCode"] == 200
    customer_body = json.loads(customer_response["body"])
    assert [item["externalId"][0]["id"] for item in customer_body] == ["customer-b"]
    assert "customer-a" not in customer_response["body"]
    assert "customer-c" not in customer_response["body"]

    role_response = reads.list_party_role_handler(
        _get(f"{PARTY_ROLE_BASE}/partyRole"), None
    )
    assert role_response["statusCode"] == 200
    assert [
        item["externalId"][0]["id"] for item in json.loads(role_response["body"])
    ] == ["r-b"]
    account_response = reads.list_account_handler(_get(f"{ACCOUNT_BASE}/account"), None)
    assert account_response["statusCode"] == 200
    assert [
        item["externalId"][0]["id"] for item in json.loads(account_response["body"])
    ] == ["ba-b"]

    # One collection decision per read; its Cedar context carries the same
    # group-covered scope the row filter used.
    assert len(vp.calls) == 3
    for call in vp.calls:
        assert call["context"]["assignedCustomers"] == {
            "set": [{"string": "customer-b"}]
        }


def test_group_member_direct_read_of_uncovered_customer_is_403_no_data(
    as_caller: Any, vp: Any, grouped: Any
) -> None:
    """Spec: Direct party read outside group coverage is forbidden — a covered
    reference is readable, an uncovered one is a TMF-shaped 403 with no item
    data."""
    as_caller(PM2)
    covered = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{grouped['customer_b']['id']}"), None
    )
    assert covered["statusCode"] == 200
    assert json.loads(covered["body"])["name"] == "B Corp"

    forbidden = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{grouped['customer_c']['id']}"), None
    )
    assert forbidden["statusCode"] == 403
    body = json.loads(forbidden["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert "C Corp" not in forbidden["body"]
    assert "customer-c" not in forbidden["body"]

    forbidden_role = reads.get_party_role_handler(
        _get(f"{PARTY_ROLE_BASE}/partyRole/{grouped['role_c']['id']}"), None
    )
    assert forbidden_role["statusCode"] == 403
    assert "role-r-c" not in forbidden_role["body"]


def test_leaving_a_group_revokes_coverage_on_the_next_request(
    as_caller: Any, vp: Any, dsql: Any, grouped: Any
) -> None:
    """Spec: Leaving a group revokes party data on the next request."""
    as_caller(PM2)
    before = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert [item["externalId"][0]["id"] for item in json.loads(before["body"])] == [
        "customer-b"
    ]
    direct_before = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{grouped['customer_b']['id']}"), None
    )
    assert direct_before["statusCode"] == 200

    _remove_group_membership(dsql, PM2.subject)

    after = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert after["statusCode"] == 200
    assert json.loads(after["body"]) == []
    direct_after = reads.get_customer_handler(
        _get(f"{CUSTOMER_BASE}/customer/{grouped['customer_b']['id']}"), None
    )
    assert direct_after["statusCode"] == 403
    body = json.loads(direct_after["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert "B Corp" not in direct_after["body"]


def test_member_of_two_groups_covers_the_union(
    as_caller: Any, vp: Any, dsql: Any, grouped: Any
) -> None:
    """Spec: A member of several groups covers the union."""
    dsql.seed_group("g-2", name="Second group")
    dsql.seed_group_customers("g-2", ["customer-a"])
    dsql.seed_group_membership("g-2", PM2.subject)
    as_caller(PM2)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 200
    ids = {item["externalId"][0]["id"] for item in json.loads(response["body"])}
    assert ids == {"customer-a", "customer-b"}
    assert "customer-c" not in response["body"]


def test_collection_resolves_coverage_once_per_request(
    as_caller: Any, vp: Any, dsql: Any, grouped: Any
) -> None:
    """The Cedar context and the row filter share ONE shared-directory read
    (``directory_scope``): no second local assignment query."""
    as_caller(PM2)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 200
    coverage_reads = [
        sql for sql, _params in dsql.executed if "identity_customer_assignment" in sql
    ]
    assert len(coverage_reads) == 1
    assert "identity_user_group_member" in coverage_reads[0]
    assert "UNION ALL" in coverage_reads[0]


def test_program_manager_collection_includes_supervised_group_coverage(
    as_caller: Any, grouped: Any
) -> None:
    """Spec: Group coverage extends a program manager's supervised union for
    party data — pgm-1 oversees pm-2 (no direct assignment, member of g-1
    covering customer-b) and reads customer-b's references."""
    policy = _ProgramManagerPolicyClient()
    deps.set_vp_client(policy)
    as_caller(PGM)
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert [item["externalId"][0]["id"] for item in body] == ["customer-b"]
    assert "customer-a" not in response["body"]
    assert "customer-c" not in response["body"]
    assert len(policy.calls) == 1
    assert policy.calls[0]["context"]["supervisedPMs"] == {
        "set": [{"string": PM2.subject}]
    }
    assert policy.calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": "customer-b"}]
    }


def test_collection_directory_failure_fails_closed_503_policy_unavailable(
    as_caller: Any, vp: Any, dsql: Any, grouped: Any
) -> None:
    """A directory read failure fails closed: 503 PolicyServiceUnavailable,
    no item data, no policy decision and the request.unavailable audit row."""
    as_caller(PM2)
    dsql._fail_on = "identity_user_group_member"
    response = reads.list_customer_handler(_get(f"{CUSTOMER_BASE}/customer"), None)
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["code"] == "503"
    assert body["reason"] == "PolicyServiceUnavailable"
    assert "customer-b" not in response["body"]
    assert vp.calls == []
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert any(
        row["action"] == "request.unavailable" and row["outcome"] == "failed"
        for row in audit_rows
    )


def test_transient_collection_coverage_failure_fails_closed_503_with_audit(
    as_caller: Any, vp: Any, dsql: Any, grouped: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-1 regression: a one-shot (transient) coverage-read failure on a
    non-admin caller fails closed for every collection — 503
    PolicyServiceUnavailable, zero rows, no policy decision and one
    ``request.unavailable`` audit row. The failure must never be swallowed
    into an unfiltered (``row_filter=None``) query."""
    as_caller(PM2)
    original_execute = dsql.execute
    tripped = False

    def flaky_execute(sql: str, params: Any = None) -> Any:
        nonlocal tripped
        if not tripped and "identity_user_group_member" in sql:
            tripped = True
            dsql.executed.append((sql, params))
            raise RuntimeError("transient DSQL error")
        return original_execute(sql, params)

    monkeypatch.setattr(dsql, "execute", flaky_execute)

    cases = [
        (reads.list_customer_handler, f"{CUSTOMER_BASE}/customer", "party_customer"),
        (reads.list_party_role_handler, f"{PARTY_ROLE_BASE}/partyRole", "party_role"),
        (reads.list_account_handler, f"{ACCOUNT_BASE}/account", "party_account"),
    ]
    for handler, path, table in cases:
        tripped = False
        dsql.executed.clear()
        dsql.tables["identity_audit_entry"] = []
        vp.calls.clear()
        response = handler(_get(path), None)
        assert response["statusCode"] == 503
        body = json.loads(response["body"])
        assert body["code"] == "503"
        assert body["reason"] == "PolicyServiceUnavailable"
        # Zero rows: no collection query ran, no item data or paging header.
        assert not any(f"FROM {table}" in sql for sql, _params in dsql.executed)
        assert "A Corp" not in response["body"]
        assert "B Corp" not in response["body"]
        assert "C Corp" not in response["body"]
        assert "x-total-count" not in response["headers"]
        assert "x-result-count" not in response["headers"]
        assert vp.calls == []  # fail closed before any policy decision
        audit_rows = dsql.tables.get("identity_audit_entry", [])
        assert len(audit_rows) == 1
        assert audit_rows[0]["action"] == "request.unavailable"
        assert audit_rows[0]["outcome"] == "failed"
        assert audit_rows[0]["actor"] == PM2.subject
        assert audit_rows[0]["target"] == "PartyCollection"
        assert tripped


def test_shared_coverage_resolution_leaves_no_local_assignment_sql() -> None:
    """Coverage resolves through the one shared directory helper — no local
    ``identity_customer_assignment`` SQL remains in reads.py or resolution.py."""
    from party_account import resolution

    for module in (reads, resolution):
        assert "identity_customer_assignment" not in inspect.getsource(module)
    assert "from galaxy_common.directory import customer_scope" in inspect.getsource(
        reads
    )
