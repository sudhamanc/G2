"""Tests for the committed date (``expectedCompletionDate``) API changes
(add-four-date-model task 2.4).

Covers the product-ordering spec scenarios for:

- the settable expected completion date (offset timestamps normalised to UTC;
  malformed/date-only/naive values 400; ``completed``/``held`` 409);
- the ``ProductOrderAttributeValueChangeEvent`` outbox publish (one event only
  when a date actually changed, none on a description-only patch, none on a
  refused patch, none on an ``Idempotency-Key`` replay);
- the dedicated Cedar action ``setProductOrderCommitmentDate`` (orderOperations
  and admin allowed, ``customerProjectManager``-only 403 with no change, no
  event and no data in the body, no token 401, policy outage 503, mixed patch
  requires both actions, ``requestedCompletionDate`` stays under
  ``manageProductOrder``);
- the audit ``update`` row recording the actor and the old/new date values.

Driven through the router with the in-memory DSQL and a role-aware fake policy
client (the delivered Cedar action set, no AWS).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common import TmfApiError, TmfErrorKind, TmfRequest
from galaxy_common.auth import use_caller
from galaxy_common.events import HubPublishError
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from product_ordering_principals import ADMIN, ORDER_OPERATIONS, PM

from product_ordering import deps, orders, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
COMMITMENT_ACTION = "setProductOrderCommitmentDate"
MANAGE_ACTION = "manageProductOrder"

#: The keys the TMF ``Error`` schema may carry (never item data).
_TMF_ERROR_KEYS = {"code", "reason", "message", "status", "referenceError", "@type"}

#: Default seed timestamps (tz-aware UTC instants).
ACCEPTED_AT = "2027-01-01T00:00:00+00:00"
REQUESTED_DATE = "2027-03-31T00:00:00+00:00"
COMMITTED_DATE = "2027-02-20T00:00:00+00:00"


class RoleAwarePolicyClient:
    """A Cedar-like policy fake: a User principal is allowed an action only
    when one of its roles matches ``allowed_roles``; everything else is an
    implicit deny. Records every decision (so tests can assert which actions
    the handler asked for)."""

    def __init__(
        self,
        *,
        allowed_roles: dict[str, set[str]] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.allowed_roles = allowed_roles or {}
        self.raises = raises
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
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        roles: set[str] = set()
        if entities:
            attributes = entities[0].get("attributes", {})
            role_set = attributes.get("roles", {}).get("set", [])
            roles = {
                str(entry.get("string", ""))
                for entry in role_set
                if isinstance(entry, dict)
            }
        allowed: set[str] = set()
        for role in roles:
            allowed |= self.allowed_roles.get(role, set())
        action_id = str(action.get("actionId", ""))
        decision = "ALLOW" if action_id in allowed else "IMPLICIT_DENY"
        return IsAuthorizedResult(decision=decision)


def _policy(
    allowed_roles: dict[str, set[str]] | None = None,
    *,
    raises: Exception | None = None,
) -> RoleAwarePolicyClient:
    client = RoleAwarePolicyClient(allowed_roles=allowed_roles, raises=raises)
    deps.set_vp_client(client)
    return client


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _assert_tmf_error(
    result: dict[str, Any], status: int, reason: str | None = None
) -> dict[str, Any]:
    assert result["statusCode"] == status
    body: dict[str, Any] = _body(result)
    assert set(body) <= _TMF_ERROR_KEYS
    assert body["code"] == str(status)
    assert body["reason"]
    if reason is not None:
        assert body["reason"] == reason
    return body


def _seed_order(
    dsql: Any,
    *,
    state: str = "inProgress",
    expected_completion_date: Any = None,
    requested_completion_date: Any = None,
    description: Any = None,
    external_id: str | None = "po-1",
) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": external_id,
                "state": state,
                "category": "enterprise",
                "description": description,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": requested_completion_date,
                "expected_completion_date": expected_completion_date,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": ACCEPTED_AT,
                "updated_at": ACCEPTED_AT,
            }
        ],
    )
    return order_id


def _patch(
    order_id: str,
    body: Any,
    *,
    key: str | None = None,
    correlation: str | None = None,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/merge-patch+json"}
    if key is not None:
        headers["Idempotency-Key"] = key
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    result: dict[str, Any] = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            headers=headers,
            body=body,
        ),
        None,
    )
    return result


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_ordering_outbox", []))


def _update_audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return [
        row
        for row in dsql.tables.get("audit_record", [])
        if row.get("action") == "update"
    ]


def _action_ids(policy: RoleAwarePolicyClient) -> list[str]:
    return [str(call["action"]["actionId"]) for call in policy.calls]


# ==========================================================================
# Setting the committed date (spec: the settable expected completion date)
# ==========================================================================


def test_order_operations_sets_the_committed_date(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    policy = _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(
        dsql,
        requested_completion_date=REQUESTED_DATE,
        description="keep me",
    )
    result = _patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        correlation="corr-1",
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["expectedCompletionDate"] == COMMITTED_DATE
    assert body["requestedCompletionDate"] == REQUESTED_DATE
    assert body["description"] == "keep me"
    assert body["state"] == "inProgress"
    # Exactly one attribute-value-change event, committed in the same
    # transaction as the update.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert (
        envelope["type"]
        == "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:product-ordering"
    assert envelope["subject"] == order_id
    assert envelope["orderid"] == order_id
    assert envelope["correlationid"] == "corr-1"
    payload = envelope["data"]["event"]["productOrder"]
    assert payload["id"] == order_id
    assert payload["expectedCompletionDate"] == COMMITTED_DATE
    assert payload["requestedCompletionDate"] == REQUESTED_DATE
    assert payload["changedFields"] == ["expectedCompletionDate"]
    assert len(_outbox_rows(dsql)) == 1
    assert _action_ids(policy) == [COMMITMENT_ACTION]
    # The audit update entry records the actor and the old/new date values.
    audit_rows = _update_audit_rows(dsql)
    assert len(audit_rows) == 1
    row = audit_rows[0]
    assert row["entity_type"] == "productOrder"
    assert row["order_id"] == order_id
    assert row["actor_id"] == ORDER_OPERATIONS.subject
    assert row["actor_type"] == "human"
    assert row["old_values"]["expectedCompletionDate"] is None
    assert row["new_values"]["expectedCompletionDate"] == COMMITTED_DATE
    assert row["correlation_id"] == "corr-1"


def test_administrator_sets_the_committed_date(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    policy = _policy({"admin": {COMMITMENT_ACTION, MANAGE_ACTION}})
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    assert result["statusCode"] == 200
    assert _body(result)["expectedCompletionDate"] == COMMITTED_DATE
    assert len(publisher.published) == 1
    assert _action_ids(policy) == [COMMITMENT_ACTION]


def test_audit_records_old_and_new_committed_date(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    old_date = "2027-02-10T00:00:00+00:00"
    order_id = _seed_order(dsql, expected_completion_date=old_date)
    result = _patch(order_id, {"expectedCompletionDate": "2027-02-20T00:00:00Z"})
    assert result["statusCode"] == 200
    rows = _update_audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["old_values"]["expectedCompletionDate"] == old_date
    assert rows[0]["new_values"]["expectedCompletionDate"] == COMMITTED_DATE
    assert rows[0]["actor_id"] == ORDER_OPERATIONS.subject


# ==========================================================================
# Date validation (offset normalised; bare/naive/malformed → 400)
# ==========================================================================


def test_offset_timestamp_is_accepted_and_normalised_to_utc(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"expectedCompletionDate": "2027-02-20T02:00:00+02:00"})
    assert result["statusCode"] == 200
    assert _body(result)["expectedCompletionDate"] == COMMITTED_DATE
    assert (
        publisher.published[0]["data"]["event"]["productOrder"][
            "expectedCompletionDate"
        ]
        == COMMITTED_DATE
    )


@pytest.mark.parametrize(
    "value",
    [
        "next week",  # malformed
        "2027-02-20",  # bare date (no timezone offset or time)
        "2027-02-20T00:00:00",  # timestamp without a timezone offset
        1760000000,  # JSON number is not an RFC 3339 date-time string
    ],
)
def test_malformed_or_bare_date_is_400_unchanged_and_no_event(
    as_caller: Any, dsql: Any, publisher: Any, value: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql, expected_completion_date="2027-02-10T00:00:00+00:00")
    result = _patch(order_id, {"expectedCompletionDate": value})
    body = _assert_tmf_error(result, 400, "InvalidInput")
    assert "expectedCompletionDate" in str(body.get("message", ""))
    assert (
        dsql.tables["product_order"][0]["expected_completion_date"]
        == "2027-02-10T00:00:00+00:00"
    )
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert _update_audit_rows(dsql) == []


# ==========================================================================
# State guard (completed / held → 409)
# ==========================================================================


@pytest.mark.parametrize("state", ["completed", "held"])
def test_completed_and_held_orders_refuse_the_date_change(
    as_caller: Any, dsql: Any, publisher: Any, state: str
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql, state=state)
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    _assert_tmf_error(result, 409, "StateConflict")
    assert dsql.tables["product_order"][0]["expected_completion_date"] is None
    assert dsql.tables["product_order"][0]["state"] == state
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert _update_audit_rows(dsql) == []


# ==========================================================================
# Authorization (dedicated Cedar action, fail closed)
# ==========================================================================


def test_customer_project_manager_is_forbidden_with_no_change_event_or_data(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(PM)
    policy = _policy({})  # customerProjectManager holds neither action
    order_id = _seed_order(dsql, expected_completion_date="2027-02-10T00:00:00+00:00")
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    body = _assert_tmf_error(result, 403, "Forbidden")
    assert set(body) <= _TMF_ERROR_KEYS
    assert order_id not in json.dumps(body)
    assert "expectedCompletionDate" not in json.dumps(body)
    assert (
        dsql.tables["product_order"][0]["expected_completion_date"]
        == "2027-02-10T00:00:00+00:00"
    )
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert _update_audit_rows(dsql) == []
    assert _action_ids(policy) == [COMMITMENT_ACTION]


def test_patch_without_valid_token_is_401(dsql: Any, publisher: Any) -> None:
    # No as_caller injection: the real handler-side authenticate runs and
    # rejects the missing bearer token before the policy decision.
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    _assert_tmf_error(result, 401)
    assert dsql.tables["product_order"][0]["expected_completion_date"] is None
    assert publisher.published == []


def test_policy_service_unavailability_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy(raises=RuntimeError("VP timeout"))
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    _assert_tmf_error(result, 503, "PolicyServiceUnavailable")
    assert dsql.tables["product_order"][0]["expected_completion_date"] is None
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert _update_audit_rows(dsql) == []


def test_mixed_patch_requires_both_actions_and_denies_order_operations(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """orderOperations holds only the commitment action: a mixed patch that
    also changes description must be refused with 403 — no escalation."""
    as_caller(ORDER_OPERATIONS)
    policy = _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql, description="old description")
    result = _patch(
        order_id,
        {"expectedCompletionDate": COMMITTED_DATE, "description": "new description"},
    )
    _assert_tmf_error(result, 403, "Forbidden")
    assert _action_ids(policy) == [COMMITMENT_ACTION, MANAGE_ACTION]
    row = dsql.tables["product_order"][0]
    assert row["expected_completion_date"] is None
    assert row["description"] == "old description"
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert _update_audit_rows(dsql) == []


def test_mixed_patch_is_allowed_when_both_actions_are_permitted(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    policy = _policy({"admin": {COMMITMENT_ACTION, MANAGE_ACTION}})
    order_id = _seed_order(dsql, description="old description")
    result = _patch(
        order_id,
        {"expectedCompletionDate": COMMITTED_DATE, "description": "new description"},
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["expectedCompletionDate"] == COMMITTED_DATE
    assert body["description"] == "new description"
    assert _action_ids(policy) == [COMMITMENT_ACTION, MANAGE_ACTION]
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["data"]["event"]["productOrder"]["changedFields"] == [
        "expectedCompletionDate"
    ]
    audit_row = _update_audit_rows(dsql)[0]
    assert audit_row["old_values"]["description"] == "old description"
    assert audit_row["new_values"]["description"] == "new description"
    assert audit_row["old_values"]["expectedCompletionDate"] is None
    assert audit_row["new_values"]["expectedCompletionDate"] == COMMITTED_DATE


def test_requested_completion_date_change_needs_manage_product_order(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    policy = _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql, requested_completion_date=REQUESTED_DATE)
    result = _patch(order_id, {"requestedCompletionDate": "2027-04-15T00:00:00Z"})
    _assert_tmf_error(result, 403, "Forbidden")
    assert _action_ids(policy) == [MANAGE_ACTION]
    assert (
        dsql.tables["product_order"][0]["requested_completion_date"] == REQUESTED_DATE
    )
    assert publisher.published == []
    assert _update_audit_rows(dsql) == []


def test_requested_completion_date_change_publishes_one_event(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    _policy({"admin": {COMMITMENT_ACTION, MANAGE_ACTION}})
    order_id = _seed_order(dsql, requested_completion_date=REQUESTED_DATE)
    result = _patch(order_id, {"requestedCompletionDate": "2027-04-15T00:00:00+00:00"})
    assert result["statusCode"] == 200
    assert _body(result)["requestedCompletionDate"] == "2027-04-15T00:00:00+00:00"
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["subject"] == order_id
    payload = envelope["data"]["event"]["productOrder"]
    assert payload["requestedCompletionDate"] == "2027-04-15T00:00:00+00:00"
    assert payload["expectedCompletionDate"] is None
    assert payload["changedFields"] == ["requestedCompletionDate"]
    audit_row = _update_audit_rows(dsql)[0]
    assert audit_row["old_values"]["requestedCompletionDate"] == REQUESTED_DATE
    assert audit_row["new_values"]["requestedCompletionDate"] == (
        "2027-04-15T00:00:00+00:00"
    )


def test_non_object_body_takes_the_manage_product_order_path(
    dsql: Any,
) -> None:
    order_id = _seed_order(dsql)
    policy = _policy({"orderOperations": {MANAGE_ACTION}})
    body: Any = ["expectedCompletionDate", COMMITTED_DATE]
    request = TmfRequest(
        method="PATCH",
        path=f"{COLLECTION}/{order_id}",
        headers={},
        query={},
        json=body,
        raw_body=json.dumps(body),
    )
    with use_caller(ORDER_OPERATIONS), pytest.raises(TmfApiError) as excinfo:
        orders.update_product_order(request)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert _action_ids(policy) == [MANAGE_ACTION]
    assert dsql.tables["product_order"][0]["expected_completion_date"] is None


# ==========================================================================
# Event rules: no event on unchanged dates, description-only, replay; publish
# failure absorbed
# ==========================================================================


def test_description_only_patch_publishes_nothing(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    policy = _policy({"admin": {COMMITMENT_ACTION, MANAGE_ACTION}})
    order_id = _seed_order(dsql, description="old description")
    result = _patch(order_id, {"description": "new description"})
    assert result["statusCode"] == 200
    assert _body(result)["description"] == "new description"
    assert _action_ids(policy) == [MANAGE_ACTION]
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    audit_row = _update_audit_rows(dsql)[0]
    assert audit_row["old_values"]["description"] == "old description"
    assert audit_row["new_values"]["description"] == "new description"


def test_unchanged_date_publishes_no_event(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    _policy({"admin": {COMMITMENT_ACTION, MANAGE_ACTION}})
    order_id = _seed_order(dsql, expected_completion_date=COMMITTED_DATE)
    # Same instant expressed with an offset — no actual date change.
    result = _patch(order_id, {"expectedCompletionDate": "2027-02-20T02:00:00+02:00"})
    assert result["statusCode"] == 200
    assert _body(result)["expectedCompletionDate"] == COMMITTED_DATE
    assert publisher.published == []
    assert _outbox_rows(dsql) == []


def test_replay_under_same_idempotency_key_publishes_no_second_event(
    as_caller: Any, dsql: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    order_id = _seed_order(dsql, requested_completion_date=REQUESTED_DATE)
    first = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE}, key="k-1")
    assert first["statusCode"] == 200
    assert len(publisher.published) == 1
    second = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE}, key="k-1")
    assert second["statusCode"] == 200
    assert _body(second)["id"] == _body(first)["id"]
    assert len(publisher.published) == 1
    assert len(_outbox_rows(dsql)) == 1
    assert len(_update_audit_rows(dsql)) == 1


def test_event_publish_failure_is_absorbed(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _policy({"orderOperations": {COMMITMENT_ACTION}})
    publisher.raises = HubPublishError(500, "hub unavailable")
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"expectedCompletionDate": COMMITTED_DATE})
    # The commit succeeded and the response is unaffected; the outbox row
    # stays unpublished for the hub sweeper.
    assert result["statusCode"] == 200
    assert _body(result)["expectedCompletionDate"] == COMMITTED_DATE
    rows = _outbox_rows(dsql)
    assert len(rows) == 1
    assert rows[0].get("published_at") is None
