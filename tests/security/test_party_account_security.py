"""Party-account security tests (task 9.2 of add-party-account).

The threat-model build-stage verification items, exercised through the **real**
router and handlers (the ``party_account_wsgi`` contract harness), not just at
the unit level:

* **(a) TM-PA-01 — ``resolveReferenceByExternalId`` per-item gate + the
  named-Client permit.** An assigned PM is allowed; an **unassigned PM is
  denied 403 with no item data**; the product-ordering M2M client is allowed
  via the named-Client permit; **any other Client principal is denied** (never
  a blanket ``principal is Client`` grant). The policy decisions are made by
  :class:`DeployedCedarSemantics`, a faithful stand-in for the **deployed**
  Cedar policy set (``infra/lib/party-account-stack.ts`` + the identity
  stack's ``adminFullAccess``) — unlike the service's permissive unit fake
  (which lets *any* Client through), it pins the named-Client permit, so it
  catches the TM-PA-01 gap. A **real-Cedar-engine** verification of the same
  policy text (``cedarpy``, the Rust Cedar engine) runs when available
  (``uv run --with cedarpy pytest tests/security``) — the m-0015 lesson.
* **(b) TM-PA-02 — ``resolvePartyContext`` PM row-filter.** A PM resolving a
  reference of an unassigned customer gets ``unresolvable`` ``notFound``,
  indistinguishable from an unknown id — no name/existence leak. (The row
  filter is SQL, not Cedar — ``resolvePartyContext`` is authentication-only.)
* **(c) collection row-filter + per-item decision** against the deployed
  policy semantics: a PM collection query returns only assigned customers; a
  PM filtering by an unassigned customer is 403; direct items make a per-item
  decision.
* **(d) role gates.** A non-order-operations caller recording an interaction
  is 403 (no row); a non-admin triggering a sync is 403 (no run).
* **(e) T-8 — the M2M secret never leaks.** A sentinel client secret appears
  in no log record, exception message or response on the token-exchange
  failure path; ``assert_no_secrets`` guards the outbox write.
* **(f) TM-PA-03 — async idempotency on the queue path + principal-scoped
  key isolation.** The same ``Idempotency-Key`` submitted twice **on the
  queue path** → the original result, one side effect (the reworded spec
  scenarios "Duplicate async recording with the same key produces one
  interaction" / "Duplicate async resolution with the same key returns the
  original result"). Sync-REST and async keys are **principal-scoped per
  entry path** and never collide across paths — the isolation is the
  **intended** security behavior (threat-model TM-PA-03 / T-11; factory
  arbitration m-0336, spec reword m-0337), pinned here as passing tests.

Run (from the repository root)::

    uv run pytest tests/security/test_party_account_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security/test_party_account_security.py -q
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (its module docstring) — so the
# block is deliberately NOT isort-ordered (I001 suppressed).
from party_account_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    CUSTOMER_A_ID,
    CUSTOMER_B_ID,
    GROUP_PM_CALLER,
    IDEMPOTENCY_TABLE,
    ORDER_OPERATIONS_CALLER,
    OTHER_CLIENT_CALLER,
    PGM_CALLER,
    PM_CALLER,
    PRODUCT_ORDERING_M2M_CALLER,
    call,
    dsql,
    idempotency_table_env,
    remove_group_member,
    reset_harness,
    seed_group_coverage,
    seed_program_assignment,
    set_caller,
)
from party_account import deps
from galaxy_common.policy import IsAuthorizedResult

#: The product-ordering M2M client id the named-Client permit
#: (``name/partyResolveReferenceClient``) pins — ``principal == Client::<id>``.
PRODUCT_ORDERING_M2M_CLIENT_ID = "client-product-ordering-m2m"

#: The sentinel M2M client secret: it must never appear in a log record,
#: response body or exception message on any failure path (T-8).
SENTINEL_SECRET = "SENTINEL-M2M-SECRET-DO-NOT-LEAK-9f86d081884c7d65"


# ===========================================================================
# A faithful stand-in for the DEPLOYED Cedar policy set
# ===========================================================================


class DeployedCedarSemantics:
    """A policy client that evaluates the **deployed** Cedar policy semantics.

    Mirrors the policy statements in ``infra/lib/party-account-stack.ts``
    (``PartyReadCollection``, ``PartyReadAssignedRecord``,
    ``PartyRecordInteraction``, ``PartyTriggerReferenceSync``,
    ``PartyResolveReferenceClient``) plus the identity stack's
    ``adminFullAccess``. Unlike the service's permissive unit fake (which lets
    *any* ``Client`` through ``readPartyData``), this pins the **named-Client**
    permit — only the product-ordering M2M client passes; **any other Client
    principal is denied** (TM-PA-01). It is the build-stage stand-in for the
    real engine; the ``cedarpy``-based test below verifies the same policy
    text with the actual Rust Cedar engine when available.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        kind = str(principal.get("entityType"))
        entity_id = str(principal.get("entityId"))
        action_id = str(action.get("actionId"))
        resource_type = str(resource.get("entityType"))
        roles = self._roles(entities)
        assigned = self._assigned(context)
        target = self._target(context)

        # adminFullAccess (identity stack): an admin User permits everything.
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")

        if action_id == "readPartyData":
            # The named-Client permit (TM-PA-01): the product-ordering M2M
            # client, on ANY readPartyData resource (the permit's `resource`
            # is a wildcard). NEVER a blanket `principal is Client`.
            if kind == "Client" and entity_id == PRODUCT_ORDERING_M2M_CLIENT_ID:
                return IsAuthorizedResult(decision="ALLOW")
            # The delivered PM permits + the two additive programManager
            # readPartyData permits (add-user-groups task 5.5): the role
            # admits the collection, and the per-item permit requires the
            # target customer in context.assignedCustomers (the supervised
            # union for a program manager).
            if kind == "User" and (
                "customerProjectManager" in roles or "programManager" in roles
            ):
                if resource_type == "PartyCollection":
                    # The role admits the collection — the handler row-filters.
                    return IsAuthorizedResult(decision="ALLOW")
                if resource_type == "PartyRecord":
                    # The record is allowed only for a covered customer.
                    if target is not None and target in assigned:
                        return IsAuthorizedResult(decision="ALLOW")
                    return IsAuthorizedResult(decision="IMPLICIT_DENY")
            # Any other principal (another Client, a user holding neither
            # customerProjectManager, programManager nor admin) is denied.
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "recordPartyInteraction":
            # orderOperations (admin already permitted above).
            if kind == "User" and "orderOperations" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "triggerReferenceSync":
            # admin only (admin already permitted above).
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }

    @staticmethod
    def _assigned(context: dict[str, Any]) -> set[str]:
        assigned = context.get("assignedCustomers") or {}
        return {
            str(entry.get("string"))
            for entry in assigned.get("set", [])
            if isinstance(entry, dict)
        }

    @staticmethod
    def _target(context: dict[str, Any]) -> str | None:
        target = context.get("targetCustomer")
        if isinstance(target, dict):
            return str(target.get("string"))
        return None


@pytest.fixture
def deployed_cedar() -> DeployedCedarSemantics:
    """Wire the faithful deployed-policy client into the handler's seam."""
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module (the
    harness's table name — shared with the contract module's runs)."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


# ===========================================================================
# (a) TM-PA-01 — resolveReferenceByExternalId per-item gate + named-Client
# ===========================================================================


def test_a_assigned_pm_resolve_reference_allowed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-01: an assigned PM resolves a reference of their customer."""
    set_caller(PM_CALLER)  # assigned to customer-a only
    result = call("GET", "/galaxy/party-account/v1/reference/customer/customer-a")
    assert result.status == 200
    assert result.body["@type"] == "Customer"
    assert result.body["name"] == "Acme Enterprises"


def test_a_unassigned_pm_resolve_reference_403_no_item_data(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-01: an unassigned PM is denied 403 with **no item data** — the
    customer's name/external id do not appear in the response."""
    set_caller(PM_CALLER)  # assigned to customer-a, NOT customer-b
    result = call("GET", "/galaxy/party-account/v1/reference/customer/customer-b")
    _assert_tmf_error(result, 403)
    body_str = str(result.body)
    assert "Globex" not in body_str, "no item data leaks on a denial"
    assert "customer-b" not in body_str, "no item data leaks on a denial"


def test_a_product_ordering_m2m_resolve_reference_allowed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-01: the product-ordering M2M client passes via the named-Client
    permit (``principal == Client::<id>``)."""
    set_caller(PRODUCT_ORDERING_M2M_CALLER)
    result = call("GET", "/galaxy/party-account/v1/reference/customer/customer-b")
    assert result.status == 200
    assert result.body["@type"] == "Customer"


def test_a_any_other_client_principal_denied(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-01: **any other Client principal is denied** — the named-Client
    permit is never a blanket ``principal is Client`` grant."""
    set_caller(OTHER_CLIENT_CALLER)  # a different M2M client id
    result = call("GET", "/galaxy/party-account/v1/reference/customer/customer-b")
    _assert_tmf_error(result, 403)
    body_str = str(result.body)
    assert "Globex" not in body_str, "no item data leaks on a denial"


def test_a_unassigned_pm_direct_get_customer_403_no_item_data(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-01: the same per-item gate applies to the direct-item reads
    (``getCustomer``) — an unassigned PM is 403 with no item data."""
    # customer-b's platform id (the harness's fixed seed id); the PM is
    # assigned to customer-a only.
    set_caller(PM_CALLER)
    denied = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_B_ID}")
    _assert_tmf_error(denied, 403)
    assert "Globex" not in str(denied.body), "no item data leaks on a denial"


# ===========================================================================
# (b) TM-PA-02 — resolvePartyContext PM row-filter
# ===========================================================================


def test_b_pm_resolving_unassigned_customer_reference_is_not_found(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-02: a PM resolving a reference of an unassigned customer gets
    ``unresolvable`` ``notFound`` — indistinguishable from an unknown id, so
    no name/existence leaks."""
    set_caller(PM_CALLER)  # assigned to customer-a only
    result = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-pm-rowfilter"},
        json_body={
            "relatedParty": [{"role": "siteContact", "externalId": "ext-party-8"}],
            "billingAccount": {"externalId": "ba-88"},
        },
    )
    assert result.status == 200
    # ext-party-8 / ba-88 belong to customer-b (unassigned) — reported
    # notFound, exactly as an unknown id would be.
    assert result.body["resolved"] == []
    unresolvable = result.body["unresolvable"]
    assert len(unresolvable) == 2
    assert all(item["reason"] == "notFound" for item in unresolvable)
    body_str = str(result.body)
    assert "Globex" not in body_str, "no name leak"
    # The reported references echo only what was submitted (no resolved data).
    for item in unresolvable:
        assert "systemOfRecord" not in item, "no resolved data leaks"
        assert "lastSyncedAt" not in item, "no resolved data leaks"


def test_b_pm_resolving_assigned_customer_reference_allowed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-02: a PM resolving a reference of their ASSIGNED customer works."""
    set_caller(PM_CALLER)
    result = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-pm-rowfilter-ok"},
        json_body={
            "relatedParty": [{"role": "siteContact", "externalId": "ext-party-3"}],
            "billingAccount": {"externalId": "ba-77"},
        },
    )
    assert result.status == 200
    assert len(result.body["resolved"]) == 2
    assert result.body["unresolvable"] == []


def test_b_not_found_indistinguishable_from_unknown(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """TM-PA-02: an out-of-scope reference and a genuinely unknown reference
    produce the **same** ``notFound`` shape — no existence oracle."""
    set_caller(PM_CALLER)
    out_of_scope = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-oos"},
        json_body={"billingAccount": {"externalId": "ba-88"}},
    )
    unknown = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-unknown"},
        json_body={"billingAccount": {"externalId": "ba-does-not-exist"}},
    )
    assert out_of_scope.status == unknown.status == 200
    oos_item = out_of_scope.body["unresolvable"][0]
    unknown_item = unknown.body["unresolvable"][0]
    # Both report notFound; the only difference is the echoed reference (what
    # the caller submitted) — no resolved data distinguishes them.
    assert oos_item["reason"] == unknown_item["reason"] == "notFound"
    assert set(oos_item) == set(unknown_item) == {"reference", "reason"}


# ===========================================================================
# (c) collection row-filter + per-item decision (deployed policy semantics)
# ===========================================================================


def test_c_pm_collection_returns_only_assigned_customers(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """A PM collection query returns only assigned customers' references."""
    set_caller(PM_CALLER)  # assigned to customer-a only
    result = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert result.status == 200
    names = {item["name"] for item in result.body}
    assert names == {"Acme Enterprises"}, "only the assigned customer appears"


def test_c_pm_filtering_by_unassigned_customer_is_403(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """A PM filtering by an unassigned customer is rejected 403."""
    set_caller(PM_CALLER)
    result = call(
        "GET", "/tmf-api/customerManagement/v5/customer?externalId=customer-b"
    )
    _assert_tmf_error(result, 403)


def test_c_admin_collection_filter_by_external_id_allowed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """An admin (and the M2M client) may filter a collection by any customer's
    external id — the unassigned-filter 403 applies to PMs only (ICA-09).
    (Defect test-3 fixed in e837e54 — the check moved inside the
    ``if assigned is not None`` row-filter branch; the xfail pin is removed.)"""
    set_caller(ADMIN_CALLER)
    result = call(
        "GET", "/tmf-api/customerManagement/v5/customer?externalId=customer-b"
    )
    assert result.status == 200
    assert {item["name"] for item in result.body} == {"Globex Corporation"}


def test_c_admin_sees_all_customers(deployed_cedar: DeployedCedarSemantics) -> None:
    """An admin sees all customers' references."""
    set_caller(ADMIN_CALLER)
    result = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert result.status == 200
    names = {item["name"] for item in result.body}
    assert names == {"Acme Enterprises", "Globex Corporation"}


def test_c_pm_party_role_collection_row_filtered(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """The party-role collection is row-filtered on ``customer_external_id``."""
    set_caller(PM_CALLER)  # assigned to customer-a only
    result = call("GET", "/tmf-api/partyManagement/v5/partyRole")
    assert result.status == 200
    for item in result.body:
        assert item["customerExternalId"] == "customer-a"


# ===========================================================================
# (g) group coverage (add-user-groups task 8.3) — the coverage basis
# ===========================================================================


def test_g_group_membership_grants_customer_party_role_and_account_plus_resolution(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Spec: 'Group membership grants customer and party data on the next
    request' — pm-2 (group member of g-1 covering customer-b, no direct
    assignment) reads only customer-b references from the customer, party-role
    and account collections, reads customer-b's item, and resolves customer-b's
    party role through resolvePartyContext."""
    seed_group_coverage(
        "g-1",
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_PM_CALLER)

    customers = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert customers.status == 200, customers.body
    assert {item["name"] for item in customers.body} == {"Globex Corporation"}
    assert "Acme" not in str(customers.body)

    roles = call("GET", "/tmf-api/partyManagement/v5/partyRole")
    assert roles.status == 200, roles.body
    assert {item["customerExternalId"] for item in roles.body} == {"customer-b"}

    accounts = call("GET", "/tmf-api/accountManagement/v5/account")
    assert accounts.status == 200, accounts.body
    assert {item["customerExternalId"] for item in accounts.body} == {"customer-b"}

    item = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_B_ID}")
    assert item.status == 200, item.body
    assert item.body["name"] == "Globex Corporation"
    reference = call("GET", "/galaxy/party-account/v1/reference/customer/customer-b")
    assert reference.status == 200, reference.body
    assert reference.body["name"] == "Globex Corporation"

    resolved = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-grp-resolve"},
        json_body={
            "relatedParty": [{"role": "siteContact", "externalId": "ext-party-8"}]
        },
    )
    assert resolved.status == 200, resolved.body
    assert [entry["externalId"] for entry in resolved.body["resolved"]] == [
        "ext-party-8"
    ]
    assert resolved.body["unresolvable"] == []


def test_g_direct_read_outside_group_coverage_is_403_no_item_data(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Spec: 'Direct party read outside group coverage is forbidden' — a
    customer reference of customer-a (outside the group's coverage) is 403
    with no item data, for both the direct item and the reference lookup."""
    seed_group_coverage(
        "g-1",
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_PM_CALLER)

    denied = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_A_ID}")
    _assert_tmf_error(denied, 403)
    assert "Acme" not in str(denied.body)
    assert "customer-a" not in str(denied.body)

    reference = call("GET", "/galaxy/party-account/v1/reference/customer/customer-a")
    _assert_tmf_error(reference, 403)
    assert "Acme" not in str(reference.body)
    assert "customer-a" not in str(reference.body)


def test_g_leaving_a_group_revokes_party_data_on_next_request(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Spec: 'Leaving a group revokes party data on the next request' — after
    the membership is removed, the collection is empty and the direct read is
    403 with no item data."""
    seed_group_coverage(
        "g-1",
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_PM_CALLER)
    before = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert before.status == 200
    assert {item["name"] for item in before.body} == {"Globex Corporation"}

    remove_group_member("g-1", "pm-two-contract-sub")
    after = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert after.status == 200
    assert after.body == []
    assert after.headers["x-total-count"] == "0"
    denied = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_B_ID}")
    _assert_tmf_error(denied, 403)
    assert "Globex" not in str(denied.body)
    reference = call("GET", "/galaxy/party-account/v1/reference/customer/customer-b")
    _assert_tmf_error(reference, 403)
    assert "Globex" not in str(reference.body)


def test_g_pgm_supervised_union_includes_group_coverage(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Spec: 'Group coverage extends a program manager's supervised union for
    party data' — pgm-1 (programManager only) oversees pm-two (group member
    covering customer-b, no direct assignment); the customer collection returns
    customer-b's reference, the item is allowed and resolution resolves
    customer-b's party role; customer-a remains denied."""
    seed_group_coverage(
        "g-1",
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    seed_program_assignment("pgm-contract-sub", "pm-two-contract-sub")
    set_caller(PGM_CALLER)

    customers = call("GET", "/tmf-api/customerManagement/v5/customer")
    assert customers.status == 200, customers.body
    assert {item["name"] for item in customers.body} == {"Globex Corporation"}
    assert customers.headers["x-total-count"] == "1"

    allowed = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_B_ID}")
    assert allowed.status == 200, allowed.body
    denied = call("GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_A_ID}")
    _assert_tmf_error(denied, 403)
    assert "Acme" not in str(denied.body)

    resolved = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-pgm-grp-resolve"},
        json_body={
            "relatedParty": [{"role": "siteContact", "externalId": "ext-party-8"}]
        },
    )
    assert resolved.status == 200, resolved.body
    assert [entry["externalId"] for entry in resolved.body["resolved"]] == [
        "ext-party-8"
    ]


# ===========================================================================
# (d) role gates — interaction recording + sync trigger
# ===========================================================================


def test_d_non_order_operations_recording_is_403_no_row(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """A caller without ``recordPartyInteraction`` (a PM) is 403 and no
    interaction is recorded."""
    set_caller(PM_CALLER)
    result = call(
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        headers={"Idempotency-Key": "key-pm-record-sec"},
        json_body={"partyExternalId": "ext-party-3", "type": "query", "content": "x"},
    )
    _assert_tmf_error(result, 403)
    set_caller(ADMIN_CALLER)
    listed = call("GET", "/galaxy/party-account/v1/partyInteraction")
    assert listed.body == [], "no interaction is recorded"


def test_d_order_operations_recording_allowed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """An order-operations caller may record an interaction."""
    set_caller(ORDER_OPERATIONS_CALLER)
    result = call(
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        headers={"Idempotency-Key": "key-ops-record-sec"},
        json_body={"partyExternalId": "ext-party-3", "type": "query", "content": "x"},
    )
    assert result.status == 201


def test_d_non_admin_trigger_is_403_no_run(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """A non-admin (a PM) triggering a sync is 403 and no sync run starts."""
    set_caller(PM_CALLER)
    result = call(
        "POST",
        "/galaxy/party-account/v1/syncRun",
        headers={"Idempotency-Key": "key-pm-trigger-sec"},
        json_body={"scope": "all"},
    )
    _assert_tmf_error(result, 403)
    set_caller(ADMIN_CALLER)
    listed = call("GET", "/galaxy/party-account/v1/syncRun")
    assert listed.headers["x-total-count"] == "0", "no sync run is started"


def test_d_admin_trigger_allowed(deployed_cedar: DeployedCedarSemantics) -> None:
    """An admin may trigger a sync."""
    set_caller(ADMIN_CALLER)
    result = call(
        "POST",
        "/galaxy/party-account/v1/syncRun",
        headers={"Idempotency-Key": "key-admin-trigger-sec"},
        json_body={"scope": "all"},
    )
    assert result.status == 200
    assert result.body["status"] == "completed"


# ===========================================================================
# (e) T-8 — the M2M secret never leaks
# ===========================================================================


def test_e_sentinel_secret_never_leaks_on_token_exchange_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T-8: the client secret is in no log, exception or response on the
    token-exchange failure path."""
    from party_account import m2m

    class SentinelSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
            return {"SecretString": SENTINEL_SECRET}

    deps.set_secrets(SentinelSecrets())
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-party-account-m2m")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/oauth2/token"
    )
    m2m.reset_token_cache()

    def failing_urlopen(request: Any, timeout: float) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen)
    with caplog.at_level(logging.DEBUG), pytest.raises(Exception) as exc_info:
        m2m.m2m_token_provider()()
    assert SENTINEL_SECRET not in str(exc_info.value)
    for record in caplog.records:
        assert SENTINEL_SECRET not in record.getMessage()
        assert SENTINEL_SECRET not in repr(record.msg)
    m2m.reset_token_cache()
    deps.set_secrets(None)


def test_e_outbox_write_guards_against_secrets() -> None:
    """T-8: ``assert_no_secrets`` guards the outbox path — an event payload
    carrying a secret-shaped value is rejected before the row is written."""
    from galaxy_common.secrets import SecretLeakError
    from party_account import events

    row = {
        "id": "role-1",
        "external_id": "ext-party-3",
        "system_of_record": "party-simulator",
        "name": "Site Contact",
        "role": "siteContact",
        "customer_external_id": "customer-a",
        "attributes": {"api_key": "AKIAIOSFODNN7EXAMPLE"},  # secret-shaped
        "status": "active",
        "last_synced_at": None,
    }
    conn = dsql()
    with pytest.raises(SecretLeakError):
        events.write_create_event(
            conn, row=row, base_path="/tmf-api/partyManagement/v5", correlation_id="c-1"
        )
    # The guarded write stored no outbox row.
    assert not conn.tables.get("party_account_outbox"), "no outbox row was written"


# ===========================================================================
# (f) TM-PA-03 — async idempotency on the queue path
# ===========================================================================


def _queue_message(command: str, key: str, body: dict[str, Any]) -> dict[str, Any]:
    """An SQS event-source record for the commands queue."""
    import json

    return {
        "messageId": f"msg-{key}",
        "receiptHandle": "rh",
        "attributes": {"approximateReceiveCount": "1"},
        "body": json.dumps(body),
        "messageAttributes": {
            "command": {"stringValue": command},
            "Idempotency-Key": {"stringValue": key},
        },
    }


def test_f_duplicate_queue_key_records_one_interaction() -> None:
    """Spec: 'Duplicate async recording with the same key produces one
    interaction' (reworded per m-0336/m-0337) — the same ``Idempotency-Key``
    submitted twice **on the queue path** records exactly one interaction
    (the queue-path dedupe the reworded spec specifies)."""
    from party_account import consumer

    message = _queue_message(
        "recordInteraction",
        "key-queue-dup",
        {"partyExternalId": "ext-party-3", "type": "query", "content": "x"},
    )
    consumer.handler({"Records": [message, dict(message, messageId="msg-2")]}, None)
    set_caller(ADMIN_CALLER)
    listed = call(
        "GET", "/galaxy/party-account/v1/partyInteraction?partyExternalId=ext-party-3"
    )
    assert len(listed.body) == 1, "exactly one interaction exists"


def _counted_resolution_core(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Wrap the queue-path resolution core with a call counter and return the
    counter list (``calls[0]`` = how many times the shared resolution core
    actually ran).

    The consumer caches the gateway (and the function reference) per command,
    so the command map must be patched **and** the cached gateways cleared —
    both before and after the wrapped runs (the
    ``test_unexpected_error_is_a_batch_item_failure`` pattern). ``monkeypatch``
    restores the command-map entry at teardown; the ``finally`` clears the
    gateways so the next test rebuilds from the restored entry.
    """
    from party_account import consumer

    real_core = consumer._COMMAND_HANDLERS["resolvePartyContext"][0]
    calls: list[int] = [0]

    def counting_core(request: Any) -> Any:
        calls[0] += 1
        return real_core(request)

    monkeypatch.setitem(
        consumer._COMMAND_HANDLERS,  # type: ignore[index]
        "resolvePartyContext",
        (counting_core, "partyContext.resolve"),
    )
    consumer._gateways.clear()
    return calls


def test_f_duplicate_queue_key_resolution_returns_original_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: 'Duplicate async resolution with the same key returns the
    original result' (reworded per m-0336/m-0337) — the same resolution
    request arriving twice over the async channel with the same key performs
    **no second resolution** (the gateway replays the original result)."""
    from party_account import consumer

    calls = _counted_resolution_core(monkeypatch)
    message = _queue_message(
        "resolvePartyContext",
        "key-queue-resolve-dup",
        {"billingAccount": {"externalId": "ba-77"}},
    )
    try:
        first = consumer.handler({"Records": [dict(message, messageId="msg-a")]}, None)
        second = consumer.handler({"Records": [dict(message, messageId="msg-b")]}, None)
    finally:
        consumer._gateways.clear()
    assert first == {"batchItemFailures": []}, "the first message is processed"
    assert second == {"batchItemFailures": []}, (
        "the duplicate is acked (original result)"
    )
    assert calls[0] == 1, "no second resolution is performed"


def test_f_sync_and_queue_interaction_keys_are_scoped_per_entry_path() -> None:
    """Spec: 'Sync and async idempotency keys are scoped per entry path'
    (reworded per m-0336/m-0337) — an interaction recorded synchronously with
    key-4, then the same recording over the async channel with key-4: the
    async recording is processed under its own key scope (the queue-path
    principal is ``anonymous``, the sync principal the verified caller), so
    it is **not** deduplicated by the synchronous recording's key, and the
    synchronous recording remains unchanged. Keys never collide across entry
    paths — this isolation is the intended security behavior (TM-PA-03/T-11).

    (Replaces the retired cross-path xfail: the literal sync-then-queue
    dedupe reading was ruled out by the factory arbitration m-0336 and the
    spec reword m-0337.)
    """
    from party_account import consumer

    set_caller(ADMIN_CALLER)
    sync = call(
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        headers={"Idempotency-Key": "key-4"},
        json_body={"partyExternalId": "ext-party-3", "type": "query", "content": "x"},
    )
    assert sync.status == 201, "the synchronous recording succeeds"
    message = _queue_message(
        "recordInteraction",
        "key-4",
        {"partyExternalId": "ext-party-3", "type": "query", "content": "x"},
    )
    response = consumer.handler({"Records": [message]}, None)
    assert response == {"batchItemFailures": []}, "the async recording is processed"
    listed = call(
        "GET", "/galaxy/party-account/v1/partyInteraction?partyExternalId=ext-party-3"
    )
    assert len(listed.body) == 2, (
        "the async recording ran under its own key scope — the sync recording "
        "remains unchanged and one async interaction was added (no cross-path "
        "dedupe, by design)"
    )


def test_f_sync_and_queue_resolution_keys_are_scoped_per_entry_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: 'Sync and async resolution keys are scoped per entry path'
    (reworded per m-0336/m-0337) — an order's party context resolved
    synchronously with key-1, then the same resolution over the async channel
    with key-1: the async request is processed under its own key scope and is
    **not** deduplicated by the synchronous resolution's key — keys never
    collide across entry paths (the intended security behavior, TM-PA-03/T-11).
    """
    from party_account import consumer

    calls = _counted_resolution_core(monkeypatch)
    set_caller(ADMIN_CALLER)
    sync = call(
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        headers={"Idempotency-Key": "key-1"},
        json_body={"billingAccount": {"externalId": "ba-77"}},
    )
    assert sync.status == 200, "the synchronous resolution succeeds"
    message = _queue_message(
        "resolvePartyContext",
        "key-1",
        {"billingAccount": {"externalId": "ba-77"}},
    )
    try:
        response = consumer.handler({"Records": [message]}, None)
    finally:
        consumer._gateways.clear()
    assert response == {"batchItemFailures": []}, "the async request is processed"
    assert calls[0] == 1, (
        "the async resolution ran under its own key scope — it was not "
        "deduplicated by the synchronous resolution's key"
    )


# ===========================================================================
# Real-Cedar-engine verification of the deployed policy text (m-0015 lesson)
# ===========================================================================

#: The deployed Cedar policy statements (mirrors
#: ``infra/lib/party-account-stack.ts`` ``cedarPolicies`` + the identity
#: stack's ``adminFullAccess``). Kept in sync with the stack by hand; the
#: ``test_cedar_policy_text_matches_the_stack`` guard below fails if the stack
#: drifts. The product-ordering M2M client id is the test's stand-in for the
#: deploy-time ``productOrderingM2mClientId``.
_DEPLOYED_POLICY_TEXT = """
permit(principal, action, resource) when { principal is User && principal.roles.contains("admin") };
permit(principal, action == GalaxyIdentity::Action::"readPartyData", GalaxyIdentity::PartyCollection)
  when { principal is User && principal.roles.contains("customerProjectManager") };
permit(principal, action == GalaxyIdentity::Action::"readPartyData", GalaxyIdentity::PartyRecord)
  when { principal is User && principal.roles.contains("customerProjectManager")
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal, action == GalaxyIdentity::Action::"readPartyData", GalaxyIdentity::PartyCollection)
  when { principal is User && principal.roles.contains("programManager") };
permit(principal, action == GalaxyIdentity::Action::"readPartyData", GalaxyIdentity::PartyRecord)
  when { principal is User && principal.roles.contains("programManager")
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal, action == GalaxyIdentity::Action::"recordPartyInteraction", resource)
  when { principal is User && principal.roles.contains("orderOperations") };
permit(principal, action == GalaxyIdentity::Action::"triggerReferenceSync", resource)
  when { principal is User && principal.roles.contains("admin") };
permit(principal == Client::"client-product-ordering-m2m", action == GalaxyIdentity::Action::"readPartyData", resource);
"""

#: The action context the delivered ``authorize`` helper passes (assignedCustomers
#: always; targetCustomer on item decisions), declared for every party action so
#: cedarpy accepts the context on each request.
_PARTY_ACTION_CONTEXT = {
    "type": "Record",
    "attributes": {
        "assignedCustomers": {"type": "Set", "element": {"type": "String"}},
        "targetCustomer": {"type": "String"},
    },
}

_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}}
                    },
                }
            },
            "Client": {"shape": {"type": "Record", "attributes": {}}},
            "PartyCollection": {"shape": {"type": "Record", "attributes": {}}},
            "PartyRecord": {"shape": {"type": "Record", "attributes": {}}},
            "PartyInteraction": {"shape": {"type": "Record", "attributes": {}}},
            "PartyReferenceSync": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            # The deployed reference schema leaves the action contexts
            # undeclared (VP validation is OFF); cedarpy requires the context
            # attributes to be declared (and present) to accept them. These are
            # exactly the two the delivered ``authorize`` helper passes
            # (assignedCustomers always; targetCustomer on item decisions), so
            # every action declares both.
            "readPartyData": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["PartyCollection", "PartyRecord"],
                    "context": _PARTY_ACTION_CONTEXT,
                }
            },
            "recordPartyInteraction": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["PartyInteraction"],
                    "context": _PARTY_ACTION_CONTEXT,
                }
            },
            "triggerReferenceSync": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["PartyReferenceSync"],
                    "context": _PARTY_ACTION_CONTEXT,
                }
            },
        },
    }
}


def _cedarpy():
    """Import cedarpy (the Rust Cedar engine) or None when absent."""
    try:
        import cedarpy

        return cedarpy
    except ImportError:
        return None


def _build_cedar_engine():
    """Build the real-Cedar engine handles for the deployed policy set.

    Returns ``(policy_set, schema, entities)`` or raises. The policy text needs
    two semantics-preserving rewrites for cedarpy 4.x's standalone parser (the
    Verified Permissions single-namespace binding does not exist there):
    (1) bare ``User``/``Client`` type references are namespace-qualified to
    ``GalaxyIdentity::User``/``GalaxyIdentity::Client``; (2) an entity-type
    resource scope (``..., GalaxyIdentity::PartyCollection)``) is rewritten to
    the wildcard ``resource`` plus a ``resource is <type>`` when-clause — the
    two forms are equivalent in Cedar, and cedarpy's parser rejects entity-type
    scopes in the principal/resource positions.
    """
    import json
    import re

    from cedarpy import Entities, PolicySet, Schema

    text = _DEPLOYED_POLICY_TEXT
    # (1) Namespace-qualify the bare entity-type references (the lookbehind
    # keeps already-qualified `GalaxyIdentity::User` untouched).
    text = re.sub(r"(?<!:)\bUser\b", "GalaxyIdentity::User", text)
    text = re.sub(r"(?<!:)\bClient\b", "GalaxyIdentity::Client", text)
    # (2) Rewrite the two entity-type resource scopes to the wildcard form.
    pattern = re.compile(
        r'permit\(principal,\s*(action == GalaxyIdentity::Action::"\w+",\s*)'
        r"GalaxyIdentity::(PartyCollection|PartyRecord)\)\s*"
        r"when\s*\{(.+?)\}\s*;",
        re.DOTALL,
    )

    def _rewrite(match: re.Match[str]) -> str:
        action, entity_type, when = match.group(1), match.group(2), match.group(3)
        return (
            f"permit(principal, {action}resource) "
            f"when {{ resource is GalaxyIdentity::{entity_type} &&{when} }};"
        )

    text = pattern.sub(_rewrite, text)

    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    entities = [
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "pm-1"}},
            "attrs": {"roles": ["customerProjectManager"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "admin-1"}},
            "attrs": {"roles": ["admin"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "pgm-1"}},
            "attrs": {"roles": ["programManager"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "plain-1"}},
            "attrs": {"roles": []},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": PRODUCT_ORDERING_M2M_CLIENT_ID,
                }
            },
            "attrs": {},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": "client-someone-else-m2m",
                }
            },
            "attrs": {},
            "parents": [],
        },
    ]
    entity_handles = Entities.from_json_str(json.dumps(entities), schema)
    return policy_set, schema, entity_handles


def _cedar_decide(
    policy_set: Any,
    schema: Any,
    entities: Any,
    *,
    principal_type: str,
    principal_id: str,
    action: str,
    resource_type: str,
    resource_id: str = "collection",
    context: dict[str, Any] | None = None,
) -> str:
    from cedarpy import is_authorized

    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        # cedarpy requires the declared context attributes to be present on
        # every request; the policies that do not reference them ignore them.
        "context": {"assignedCustomers": [], "targetCustomer": "", **(context or {})},
    }
    decision = is_authorized(request, policy_set, entities, schema).decision
    # cedarpy returns a ``Decision`` enum (``Decision.Allow``); normalise to the
    # bare name ("Allow"/"Deny"/"NoDecision").
    return str(getattr(decision, "name", decision))


@pytest.mark.skipif(
    _cedarpy() is None,
    reason="real-Cedar verification needs cedarpy: uv run --with cedarpy pytest tests/security",
)
def test_real_cedar_named_client_permit_and_pm_scoping() -> None:
    """The **real Cedar engine** (cedarpy, the Rust Cedar reference
    implementation) evaluates the deployed policy text: the named-Client permit
    lets the product-ordering M2M client through ``readPartyData`` and denies
    any other Client (TM-PA-01), and the PM record permit is scoped to assigned
    customers (TM-PA-02)."""
    policy_set, schema, entities = _build_cedar_engine()

    # TM-PA-01 — the named-Client permit.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="Client",
            principal_id=PRODUCT_ORDERING_M2M_CLIENT_ID,
            action="readPartyData",
            resource_type="PartyRecord",
            resource_id="record-a",
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="Client",
            principal_id="client-someone-else-m2m",
            action="readPartyData",
            resource_type="PartyRecord",
            resource_id="record-a",
        )
        == "Deny"
    )

    # TM-PA-02 — the PM record permit is scoped to assigned customers.
    assigned = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="readPartyData",
        resource_type="PartyRecord",
        resource_id="record-a",
        context={"assignedCustomers": ["customer-a"], "targetCustomer": "customer-a"},
    )
    unassigned = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="readPartyData",
        resource_type="PartyRecord",
        resource_id="record-a",
        context={"assignedCustomers": ["customer-a"], "targetCustomer": "customer-b"},
    )
    assert assigned == "Allow"
    assert unassigned == "Deny"

    # add-user-groups task 5.5 / 8.3 — the two additive programManager
    # readPartyData permits: the collection is allowed for programManager;
    # the record is allowed only when the target customer is in
    # context.assignedCustomers (the supervised union), regardless of set
    # order.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="pgm-1",
            action="readPartyData",
            resource_type="PartyCollection",
            context={"assignedCustomers": ["customer-b"]},
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="pgm-1",
            action="readPartyData",
            resource_type="PartyRecord",
            resource_id="record-b",
            context={
                "assignedCustomers": ["customer-b", "customer-a"],
                "targetCustomer": "customer-b",
            },
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="pgm-1",
            action="readPartyData",
            resource_type="PartyRecord",
            resource_id="record-c",
            context={
                "assignedCustomers": ["customer-b", "customer-a"],
                "targetCustomer": "customer-c",
            },
        )
        == "Deny"
    )

    # A user holding neither customerProjectManager, programManager nor admin
    # is denied on both collection and record; a Client other than the named
    # pin stays denied (unchanged).
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="plain-1",
            action="readPartyData",
            resource_type="PartyCollection",
            context={"assignedCustomers": ["customer-b"]},
        )
        == "Deny"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="plain-1",
            action="readPartyData",
            resource_type="PartyRecord",
            resource_id="record-b",
            context={
                "assignedCustomers": ["customer-b"],
                "targetCustomer": "customer-b",
            },
        )
        == "Deny"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="Client",
            principal_id="client-someone-else-m2m",
            action="readPartyData",
            resource_type="PartyCollection",
        )
        == "Deny"
    )

    # The admin permit covers everything.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type="User",
            principal_id="admin-1",
            action="triggerReferenceSync",
            resource_type="PartyReferenceSync",
        )
        == "Allow"
    )


def test_cedar_policy_text_matches_the_stack() -> None:
    """Guard against drift: the policy statements mirrored in this module must
    match the ones the ``Galaxy-dev-PartyAccount`` stack deploys. If the stack
    changes a statement, this test fails and the mirror must be updated."""
    stack = (ROOT / "infra" / "lib" / "party-account-stack.ts").read_text()
    # Each deployed statement's distinctive fragment must be present in the
    # stack source (the mirror is a faithful copy, modulo whitespace).
    fragments = [
        'principal.roles.contains("customerProjectManager")',
        'principal.roles.contains("programManager")',
        "context.assignedCustomers.contains(context.targetCustomer)",
        'principal.roles.contains("orderOperations")',
        'principal.roles.contains("admin")',
        'principal == Client::"${props.productOrderingM2mClientId}"',
        "partyReadCollectionProgramManager",
        "partyReadAssignedRecordProgramManager",
    ]
    for fragment in fragments:
        assert fragment in stack, (
            f"the deployed policy set drifted — {fragment!r} is no longer in "
            "infra/lib/party-account-stack.ts; update _DEPLOYED_POLICY_TEXT"
        )
