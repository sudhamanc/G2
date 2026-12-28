"""Unit tests for add-catalog-effective-dates-and-promotion tasks 7.1/7.2/7.3:
the service-catalog promotion-request handlers.

Driven through the router with the in-memory SQL engine (``sc_fakedb``), the
fake policy client and the fake hub publisher — no AWS, no MemStore patching, so
the real repository/promotions SQL runs with read-your-write semantics and
transactional rollback. Covers the create/cancel/list/get paths (7.1), the
approve/reject + atomic apply for both source types (7.2) and the rollback
(7.3), the fail-closed Cedar decisions, the state-machine guards and the
transactional outbox publication.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from sc_fakedb import FakeDSQL
from service_catalog_principals import ADMIN, CATALOG_MANAGER, PM, SERVICE_DESIGNER

from service_catalog import promotions, router

BASE = "/tmf-api/serviceCatalogManagement/v5"
PROMOTIONS = f"{BASE}/promotionRequest"
AUDIT_TABLE = "service_catalog_audit_record"
PROMOTION_TABLE = "service_catalog_promotion_request"
GUARD_TABLE = "service_catalog_promotion_family_guard"
SPEC_TABLE = "service_catalog_spec"
RULE_TABLE = "service_catalog_rule"
OUTBOX_TABLE = "service_catalog_outbox"


def _promotion_item(id_: str) -> str:
    return f"{PROMOTIONS}/{id_}"


def _action(id_: str, action: str) -> str:
    return f"{PROMOTIONS}/{id_}/{action}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_spec(
    dsql: FakeDSQL,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    family_name: str = "Family A",
    version_number: int = 1,
    name: str = "Spec A",
    description: str = "desc",
    service_role: str = "CFS",
    lifecycle_status: str = "active",
    environment: str = "dev",
    valid_from: str | None = None,
    valid_to: str | None = None,
    fulfillment_pattern_id: str | None = None,
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": spec_id,
        "family_key": family_key,
        "family_name": family_name,
        "version_number": version_number,
        "name": name,
        "description": description,
        "service_role": service_role,
        "lifecycle_status": lifecycle_status,
        "fulfillment_pattern_id": fulfillment_pattern_id,
        "row_version": 0,
        "created_at": "2026-12-05T10:00:00+00:00",
        "updated_at": "2026-12-05T10:00:00+00:00",
        "environment": environment,
        "valid_from": valid_from,
        "valid_to": valid_to,
    }
    dsql.seed(SPEC_TABLE, [row])
    return spec_id


def _seed_char(
    dsql: FakeDSQL,
    spec_id: str,
    *,
    name: str = "bandwidthMbps",
    value_type: str = "integer",
    required: bool = True,
    min_value: int | None = 10,
    max_value: int | None = 1000,
    allowed_values: Any = None,
    position: int = 0,
) -> None:
    dsql.seed(
        "service_catalog_characteristic",
        [
            {
                "id": str(uuid.uuid4()),
                "spec_id": spec_id,
                "position": position,
                "name": name,
                "value_type": value_type,
                "required": required,
                "min_value": min_value,
                "max_value": max_value,
                "allowed_values": allowed_values,
            }
        ],
    )


def _seed_rule(
    dsql: FakeDSQL,
    *,
    rule_id: str | None = None,
    product_spec_id: str = "ps-1",
    version_number: int = 1,
    lifecycle_status: str = "active",
    condition_version: str = "1",
    condition: Any = None,
    environment: str = "dev",
) -> str:
    rule_id = rule_id or str(uuid.uuid4())
    dsql.seed(
        RULE_TABLE,
        [
            {
                "id": rule_id,
                "product_spec_id": product_spec_id,
                "version_number": version_number,
                "lifecycle_status": lifecycle_status,
                "condition_version": condition_version,
                "condition": condition if condition is not None else [],
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
            }
        ],
    )
    return rule_id


def _seed_target(
    dsql: FakeDSQL,
    rule_id: str,
    spec_id: str,
    *,
    position: int = 0,
    service_role: str = "CFS",
    multiplicity: str = "perItem",
    mappings: Any = None,
    product_link_check: str = "linked",
) -> None:
    dsql.seed(
        "service_catalog_rule_target",
        [
            {
                "id": str(uuid.uuid4()),
                "rule_id": rule_id,
                "position": position,
                "spec_id": spec_id,
                "service_role": service_role,
                "multiplicity": multiplicity,
                "mappings": mappings if mappings is not None else [],
                "product_link_check": product_link_check,
            }
        ],
    )


def _seed_promotion(
    dsql: FakeDSQL,
    *,
    request_id: str | None = None,
    source_type: str = "specification",
    family_key: str = "family-a",
    source_version_id: str,
    target_environment: str = "test",
    state: str = "pendingApproval",
    requester_id: str = "sd-sub",
    approver_id: str | None = None,
    applied_version_id: str | None = None,
    rollback_point_version_id: str | None = None,
    decided_at: str | None = None,
) -> str:
    request_id = request_id or str(uuid.uuid4())
    dsql.seed(
        PROMOTION_TABLE,
        [
            {
                "id": request_id,
                "source_type": source_type,
                "family_key": family_key,
                "source_version_id": source_version_id,
                "target_environment": target_environment,
                "state": state,
                "requester_id": requester_id,
                "approver_id": approver_id,
                "reason": "raise it",
                "rejection_reason": None,
                "rollback_point_version_id": rollback_point_version_id,
                "applied_version_id": applied_version_id,
                "row_version": 0,
                "created_at": "2026-12-14T10:00:00+00:00",
                "updated_at": "2026-12-14T10:00:00+00:00",
                "decided_at": decided_at,
                "rolled_back_at": None,
            }
        ],
    )
    return request_id


def _promotion_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(PROMOTION_TABLE, []))


def _audit_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _outbox_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(OUTBOX_TABLE, []))


def _specs(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(SPEC_TABLE, []))


def _rules(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(RULE_TABLE, []))


# --------------------------------------------------------------------------
# Task 7.1 — create / cancel / list / get
# --------------------------------------------------------------------------


def test_create_promotion_request_succeeds(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any, moto_table: Any
) -> None:
    # Spec scenario: a service designer raises a promotion for an active dev
    # spec version → 201 pendingApproval + one PromotionStateChangeEvent.
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-1", "X-Correlation-Id": "corr-p"},
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
            "reason": "SD-WAN pattern update",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "pendingApproval"
    assert body["sourceType"] == "specification"
    assert body["targetEnvironment"] == "test"
    assert body["sourceVersionId"] == source_id
    assert body["requesterId"] == "sd-sub"
    assert result["headers"]["location"] == body["href"]
    # Exactly one PromotionStateChangeEvent (pendingApproval), subject = request.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["subject"] == body["id"]
    assert envelope["data"]["event"]["promotionRequest"]["state"] == "pendingApproval"
    # The audit row was written (promotionCreated).
    assert len(_audit_rows(dsql)) == 1
    assert _audit_rows(dsql)[0]["action"] == "promotionCreated"
    # The family-guard row exists (write-skew serializer).
    assert len(dsql.tables.get(GUARD_TABLE, [])) == 1


def test_create_rule_promotion_succeeds(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any, moto_table: Any
) -> None:
    # Spec scenario: "A decomposition rule can be promoted" — an active rule
    # version raises a pendingApproval request.
    as_caller(SERVICE_DESIGNER)
    rule_id = _seed_rule(dsql, lifecycle_status="active", environment="dev")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-rule-1"},
        body={
            "sourceType": "decompositionRule",
            "sourceVersionId": rule_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "pendingApproval"
    assert body["sourceType"] == "decompositionRule"
    # The family_key for a rule promotion is the product_spec_id.
    assert body["familyKey"] == "ps-1"


def test_create_promotion_requires_idempotency_key(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    # Idempotency-Key is required on create → the handler rejects without it.
    assert result["statusCode"] == 400
    assert _promotion_rows(dsql) == []


def test_create_unknown_source_returns_404(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-2"},
        body={
            "sourceType": "specification",
            "sourceVersionId": str(uuid.uuid4()),
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    assert _promotion_rows(dsql) == []


def test_create_non_active_source_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    # TM-02: creation on a non-active source is refused (409 StateConflict).
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-3"},
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert _promotion_rows(dsql) == []


def test_create_skip_environment_returns_400(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    # Spec scenario: "Skipping an environment is rejected" — dev → prod is 400.
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, environment="dev")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-4"},
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "prod",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert _promotion_rows(dsql) == []


def test_create_idempotency_replay(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    # Spec scenario: re-submission with the same key returns the original result.
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    body = {
        "sourceType": "specification",
        "sourceVersionId": source_id,
        "targetEnvironment": "test",
    }
    first = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "key-1"},
            body=body,
        ),
        None,
    )
    second = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "key-1"},
            body=body,
        ),
        None,
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert _body(first)["id"] == _body(second)["id"]
    # Exactly one request was created.
    assert len(_promotion_rows(dsql)) == 1


def test_create_second_pending_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    # One pending request per family.
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    _seed_promotion(dsql, source_version_id=source_id, requester_id="sd-sub")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-5"},
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "PendingPromotionExists"


def test_create_cedar_deny_returns_403(
    as_caller: Any, dsql: FakeDSQL, vp: Any, moto_table: Any
) -> None:
    # Spec scenario: "A caller without the role cannot raise a promotion".
    as_caller(PM)  # no serviceDesigner role
    vp.decision = "EXPLICIT_DENY"
    source_id = _seed_spec(dsql)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-6"},
        body={
            "sourceType": "specification",
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403
    assert _promotion_rows(dsql) == []


def test_cancel_succeeds(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Spec scenario: the requester cancels a pending request → cancelled.
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="sd-sub"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "cancelled"
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["data"]["event"]["promotionRequest"]["state"]
        == "cancelled"
    )


def test_cancel_by_non_requester_returns_403(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(PM)  # not the requester
    vp.decision = "ALLOW"
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="sd-sub"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 403
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_cancel_then_approve_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # A cancelled request can no longer be approved (409 NotPendingApproval).
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="sd-sub"
    )
    cancel = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert cancel["statusCode"] == 200
    # Now an admin tries to approve the cancelled request.
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotPendingApproval"


def test_list_and_get_promotion_requests(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    listing = router.handler(
        make_api_event(
            method="GET", path=PROMOTIONS, query_string="state=pendingApproval"
        ),
        None,
    )
    assert listing["statusCode"] == 200
    assert listing["headers"]["x-total-count"] == "1"
    assert listing["headers"]["x-result-count"] == "1"
    assert _body(listing)[0]["id"] == request_id
    item = router.handler(
        make_api_event(method="GET", path=_promotion_item(request_id)), None
    )
    assert item["statusCode"] == 200
    assert _body(item)["id"] == request_id


def test_list_source_type_filter(as_caller: Any, dsql: FakeDSQL, vp: Any) -> None:
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql)
    _seed_promotion(dsql, source_type="specification", source_version_id=source_id)
    rule_id = _seed_rule(dsql, product_spec_id="ps-2")
    _seed_promotion(
        dsql,
        source_type="decompositionRule",
        family_key="ps-2",
        source_version_id=rule_id,
    )
    listing = router.handler(
        make_api_event(
            method="GET",
            path=PROMOTIONS,
            query_string="sourceType=decompositionRule",
        ),
        None,
    )
    assert listing["statusCode"] == 200
    assert listing["headers"]["x-total-count"] == "1"
    assert _body(listing)[0]["sourceType"] == "decompositionRule"


def test_get_unknown_promotion_returns_404(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    result = router.handler(
        make_api_event(method="GET", path=_promotion_item(str(uuid.uuid4()))), None
    )
    assert result["statusCode"] == 404


# --------------------------------------------------------------------------
# Task 7.2 — approve / reject + atomic apply
# --------------------------------------------------------------------------


def test_approve_spec_promotion_applies_atomically(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Spec scenario: "Approval promotes a service specification into test" —
    # the source + children are copied into test as active, the request reaches
    # promoted, and the events are published.
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    _seed_char(dsql, source_id, name="bandwidthMbps")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "promoted"
    assert body["approverId"] == "admin-sub"
    assert body["appliedVersionId"] is not None
    # The applied version exists in test, active, version 1 (first in test).
    applied = next(r for r in _specs(dsql) if r["id"] == body["appliedVersionId"])
    assert applied["environment"] == "test"
    assert applied["lifecycle_status"] == "active"
    assert applied["version_number"] == 1
    # The characteristics were copied.
    applied_chars = [
        c
        for c in dsql.tables.get("service_catalog_characteristic", [])
        if c["spec_id"] == body["appliedVersionId"]
    ]
    assert len(applied_chars) == 1
    assert applied_chars[0]["name"] == "bandwidthMbps"
    # The source is untouched (still active in dev).
    source = next(r for r in _specs(dsql) if r["id"] == source_id)
    assert source["lifecycle_status"] == "active"
    assert source["environment"] == "dev"
    # Events: PromotionStateChangeEvent (promoted) + applied version (active).
    event_payloads = [e["data"]["event"] for e in publisher.published]
    states = [
        ev["serviceSpecification"]["lifecycleStatus"]
        for ev in event_payloads
        if "serviceSpecification" in ev
    ]
    assert "active" in states
    promo_events = [ev for ev in event_payloads if "promotionRequest" in ev]
    assert len(promo_events) == 1
    assert promo_events[0]["promotionRequest"]["state"] == "promoted"


def test_approve_spec_copies_pattern_pointer(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # The fulfillment_pattern_id pointer is copied verbatim (pattern content is
    # global; pattern promotion deferred).
    as_caller(ADMIN)
    pattern_id = str(uuid.uuid4())
    source_id = _seed_spec(dsql, environment="dev", fulfillment_pattern_id=pattern_id)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    applied = next(
        r for r in _specs(dsql) if r["id"] == _body(result)["appliedVersionId"]
    )
    assert applied["fulfillment_pattern_id"] == pattern_id


def test_approve_spec_copies_effective_dates_verbatim(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # D-2 regression (smoke 12.2): the copy binds each value into its own
    # parameter — ``environment`` must never land in the ``valid_from``
    # timestamptz slot (real DSQL: InvalidDatetimeFormat: 'dev'). The source's
    # effective dates are copied verbatim into the target environment.
    as_caller(ADMIN)
    source_id = _seed_spec(
        dsql,
        environment="dev",
        lifecycle_status="active",
        valid_from="2026-06-01T00:00:00+00:00",
        valid_to="2027-06-01T00:00:00+00:00",
    )
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    applied = next(
        r for r in _specs(dsql) if r["id"] == _body(result)["appliedVersionId"]
    )
    assert applied["environment"] == "test"
    assert applied["valid_from"] == "2026-06-01T00:00:00+00:00"
    assert applied["valid_to"] == "2027-06-01T00:00:00+00:00"


def test_approve_rule_promotion_retires_predecessor_and_upserts_head(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Spec scenario: "Promoting a rule retires the target environment's active
    # rule" — R1 active in test, R2 active in dev; promote R2 → R2 active in
    # test, R1 retired, R1 recorded as the rollback point, head points at R2.
    as_caller(ADMIN)
    r1_id = _seed_rule(
        dsql,
        product_spec_id="ps-1",
        version_number=1,
        environment="test",
        lifecycle_status="active",
    )
    r2_id = _seed_rule(
        dsql,
        product_spec_id="ps-1",
        version_number=2,
        environment="dev",
        lifecycle_status="active",
    )
    _seed_target(dsql, r2_id, str(uuid.uuid4()), position=0)
    request_id = _seed_promotion(
        dsql,
        source_type="decompositionRule",
        family_key="ps-1",
        source_version_id=r2_id,
        target_environment="test",
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "promoted"
    assert body["rollbackPointVersionId"] == r1_id
    # R1 is retired; R2's copy is active in test.
    r1 = next(r for r in _rules(dsql) if r["id"] == r1_id)
    assert r1["lifecycle_status"] == "retired"
    applied = next(r for r in _rules(dsql) if r["id"] == body["appliedVersionId"])
    assert applied["environment"] == "test"
    assert applied["lifecycle_status"] == "active"
    # The head points at the applied rule.
    head = next(
        h
        for h in dsql.tables.get("service_catalog_rule_head", [])
        if h["product_spec_id"] == "ps-1" and h["environment"] == "test"
    )
    assert head["active_rule_id"] == body["appliedVersionId"]
    # A DecompositionRuleStateChangeEvent (active) was published.
    event_payloads = [e["data"]["event"] for e in publisher.published]
    rule_states = [
        ev["decompositionRule"]["lifecycleStatus"]
        for ev in event_payloads
        if "decompositionRule" in ev
    ]
    assert "active" in rule_states


def test_approve_retires_predecessor_as_rollback_point(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # An existing active spec version in the target env is retired and recorded
    # as the rollback point.
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev")
    predecessor_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="active",
    )
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["rollbackPointVersionId"] == predecessor_id
    predecessor = next(r for r in _specs(dsql) if r["id"] == predecessor_id)
    assert predecessor["lifecycle_status"] == "retired"


def test_approve_non_admin_returns_403(as_caller: Any, dsql: FakeDSQL, vp: Any) -> None:
    # approveCatalogPromotion has no permit policy — a non-admin is implicit-deny.
    as_caller(CATALOG_MANAGER)
    vp.decision = "EXPLICIT_DENY"
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 403
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_approve_self_approval_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # The requester may not approve their own request (409 SelfApprovalDisallowed).
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="admin-sub"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "SelfApprovalDisallowed"
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_approve_not_pending_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id, state="promoted")
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotPendingApproval"


def test_approve_source_not_active_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # TM-02: the source must still be active at approval.
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, lifecycle_status="retired")
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_approve_source_expired_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # TM-04: the source's validTo must not have passed (spec sources only).
    as_caller(ADMIN)
    source_id = _seed_spec(
        dsql,
        valid_to="2020-01-01T00:00:00+00:00",  # long past
    )
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "SourceExpired"
    # The request stays pending; no target version was created.
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    assert len([s for s in _specs(dsql) if s["environment"] == "test"]) == 0


def test_approve_rule_source_has_no_expiry_guard(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # Rules carry no effective dates — the SourceExpired guard is spec-only.
    as_caller(ADMIN)
    rule_id = _seed_rule(dsql, lifecycle_status="active", environment="dev")
    request_id = _seed_promotion(
        dsql,
        source_type="decompositionRule",
        family_key="ps-1",
        source_version_id=rule_id,
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    # A rule source is approved (no validTo guard applies).
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "promoted"


def test_approve_not_yet_effective_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # Spec scenario: "Approval is blocked while validFrom is in the future".
    as_caller(ADMIN)
    source_id = _seed_spec(
        dsql,
        valid_from="2030-01-01T00:00:00+00:00",  # future
    )
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotYetEffective"
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    # No target version, no event.
    assert len([s for s in _specs(dsql) if s["environment"] == "test"]) == 0


def test_approve_atomicity_rolls_back_on_failure(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # A mid-transaction failure aborts everything: the request stays pending,
    # the target is unchanged, nothing is audited or published.
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    _seed_char(dsql, source_id)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    # Fail the characteristic insert (after the spec insert) mid-transaction.
    dsql._fail_on = "INSERT INTO service_catalog_characteristic"
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    # The apply failed (contained error), and the transaction rolled back.
    assert result["statusCode"] >= 400
    # The request is not promoted; the transaction rolled back.
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    # No version was created in test (the spec insert was rolled back).
    assert len([s for s in _specs(dsql) if s["environment"] == "test"]) == 0
    # No audit row, no outbox row.
    assert _audit_rows(dsql) == []
    assert _outbox_rows(dsql) == []


def test_reject_succeeds(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "reject"),
            body={"reason": "pattern not dry-run yet"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "rejected"
    assert body["rejectionReason"] == "pattern not dry-run yet"
    assert len(publisher.published) == 1


def test_reject_without_reason_returns_400(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "reject"), body={}),
        None,
    )
    assert result["statusCode"] == 400
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_reject_self_returns_409(as_caller: Any, dsql: FakeDSQL, vp: Any) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="admin-sub"
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "reject"),
            body={"reason": "no"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "SelfApprovalDisallowed"


# --------------------------------------------------------------------------
# Task 7.3 — rollback
# --------------------------------------------------------------------------


def _seed_promoted_spec(
    dsql: FakeDSQL,
    *,
    family_key: str = "family-a",
    target_environment: str = "test",
    requester_id: str = "sd-sub",
    applied_status: str = "active",
    rollback_point: str | None = None,
) -> tuple[str, str, str | None]:
    """Seed a promoted spec request + its applied version (+ optional rollback
    point). Returns ``(request_id, applied_version_id, rollback_point_id)``."""
    source_id = _seed_spec(dsql, family_key=family_key, environment="dev")
    applied_id = _seed_spec(
        dsql,
        family_key=family_key,
        version_number=2,
        environment=target_environment,
        lifecycle_status=applied_status,
    )
    request_id = _seed_promotion(
        dsql,
        family_key=family_key,
        source_version_id=source_id,
        target_environment=target_environment,
        state="promoted",
        requester_id=requester_id,
        approver_id="admin-sub",
        applied_version_id=applied_id,
        rollback_point_version_id=rollback_point,
        decided_at="2026-12-14T10:05:00+00:00",
    )
    return request_id, applied_id, rollback_point


def test_rollback_spec_succeeds_swaps_versions(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Spec scenario: the rollback point becomes active again, the applied
    # version is retired, the request reaches rolledBack.
    as_caller(SERVICE_DESIGNER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
    )
    request_id, applied_id, _ = _seed_promoted_spec(
        dsql, rollback_point=rollback_point_id
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "wrong characteristic default"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "rolledBack"
    assert body["rolledBackAt"] is not None
    applied = next(r for r in _specs(dsql) if r["id"] == applied_id)
    assert applied["lifecycle_status"] == "retired"
    rollback_point = next(r for r in _specs(dsql) if r["id"] == rollback_point_id)
    assert rollback_point["lifecycle_status"] == "active"


def test_rollback_rule_restores_previous_rule(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Spec scenario: "Rollback restores the previous rule version" — R1 active
    # again, R2 retired, the request rolledBack, the head points back at R1.
    as_caller(SERVICE_DESIGNER)
    r1_id = _seed_rule(
        dsql,
        product_spec_id="ps-1",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
    )
    r2_id = _seed_rule(
        dsql,
        product_spec_id="ps-1",
        version_number=2,
        environment="test",
        lifecycle_status="active",
    )
    request_id = _seed_promotion(
        dsql,
        source_type="decompositionRule",
        family_key="ps-1",
        source_version_id=str(uuid.uuid4()),
        target_environment="test",
        state="promoted",
        requester_id="sd-sub",
        approver_id="admin-sub",
        applied_version_id=r2_id,
        rollback_point_version_id=r1_id,
        decided_at="2026-12-14T10:05:00+00:00",
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "wrong target service"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "rolledBack"
    r1 = next(r for r in _rules(dsql) if r["id"] == r1_id)
    assert r1["lifecycle_status"] == "active"
    r2 = next(r for r in _rules(dsql) if r["id"] == r2_id)
    assert r2["lifecycle_status"] == "retired"
    # The head points back at the rollback point (R1).
    head = next(
        h
        for h in dsql.tables.get("service_catalog_rule_head", [])
        if h["product_spec_id"] == "ps-1" and h["environment"] == "test"
    )
    assert head["active_rule_id"] == r1_id


def test_rollback_first_promotion_leaves_no_active(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # No rollback point (the family's first promotion): the applied version is
    # retired, leaving none active in the target environment.
    as_caller(SERVICE_DESIGNER)
    request_id, applied_id, _ = _seed_promoted_spec(dsql, rollback_point=None)
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "oops"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    applied = next(r for r in _specs(dsql) if r["id"] == applied_id)
    assert applied["lifecycle_status"] == "retired"


def test_rollback_already_rolled_back_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    request_id, _applied_id, _ = _seed_promoted_spec(dsql)
    dsql.tables[PROMOTION_TABLE][0]["state"] = "rolledBack"
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "again"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "AlreadyRolledBack"


def test_rollback_not_most_recent_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # An older promotion cannot be rolled back when a newer one exists.
    as_caller(SERVICE_DESIGNER)
    request_id, applied_id, _ = _seed_promoted_spec(dsql)
    # Seed a NEWER promoted request in the same family + target env.
    newer_source = _seed_spec(
        dsql, family_key="family-a", version_number=3, environment="dev"
    )
    _seed_promotion(
        dsql,
        family_key="family-a",
        source_version_id=newer_source,
        target_environment="test",
        state="promoted",
        decided_at="2026-12-15T10:05:00+00:00",  # newer than the first
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "too old"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotMostRecentPromotion"
    # Nothing changed: the applied version is still active.
    applied = next(r for r in _specs(dsql) if r["id"] == applied_id)
    assert applied["lifecycle_status"] == "active"


def test_rollback_without_reason_returns_400(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    request_id, applied_id, _ = _seed_promoted_spec(dsql)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "rollback"), body={}),
        None,
    )
    assert result["statusCode"] == 400
    applied = next(r for r in _specs(dsql) if r["id"] == applied_id)
    assert applied["lifecycle_status"] == "active"


def test_rollback_tm03_applied_not_active_returns_409(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # TM-03: the expiry sweep already retired the applied version (its copied
    # validTo passed) → the swap is a 409 StateConflict, nothing changed.
    as_caller(SERVICE_DESIGNER)
    request_id, _applied_id, _ = _seed_promoted_spec(
        dsql,
        applied_status="retired",  # already retired by the sweep
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "expired"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    # The request stays promoted (nothing changed).
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "promoted"


# ==========================================================================
# Composed-statement goldens (design §E.3; task 8.4)
# ==========================================================================

_PROMOTION_COLUMNS_TEXT = (
    "id, source_type, family_key, source_version_id, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at"
)


def test_composed_statement_column_constant_is_a_tuple_with_legacy_text() -> None:
    """Task 8.4 (design §E.1(a) / §E.3): ``_PROMOTION_COLUMNS`` is a tuple of
    column names whose ``", "`` join is byte-identical to the legacy text, and
    the hand-built list SQL constants are gone."""
    assert promotions._PROMOTION_COLUMNS == tuple(_PROMOTION_COLUMNS_TEXT.split(", "))
    for deleted in (
        "_COUNT_BASE",
        "_SELECT_BASE",
        "_LIST_ORDER_BY",
        "_LIST_LIMIT_OFFSET",
    ):
        assert not hasattr(promotions, deleted)


def test_composed_statement_select_constants_are_byte_identical() -> None:
    """Task 8.4 (design §E.3): the migrated SELECT constant equals the text
    captured before the migration."""
    assert promotions._SELECT_PROMOTION_BY_ID == (
        f"SELECT {_PROMOTION_COLUMNS_TEXT} FROM service_catalog_promotion_request "
        "WHERE id = %s"
    )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        pytest.param(
            {
                "state": None,
                "target_environment": None,
                "source_type": None,
                "family_key": None,
                "offset": 0,
                "limit": 10,
            },
            [
                ("SELECT COUNT(*) FROM service_catalog_promotion_request", ()),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    (10, 0),
                ),
            ],
            id="zero-filters",
        ),
        pytest.param(
            {
                "state": "pendingApproval",
                "target_environment": None,
                "source_type": None,
                "family_key": None,
                "offset": 1,
                "limit": 5,
            },
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_promotion_request "
                        "WHERE state = %s"
                    ),
                    ("pendingApproval",),
                ),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "WHERE state = %s "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    ("pendingApproval", 5, 1),
                ),
            ],
            id="state-filter",
        ),
        pytest.param(
            {
                "state": None,
                "target_environment": "test",
                "source_type": None,
                "family_key": None,
                "offset": 0,
                "limit": 3,
            },
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_promotion_request "
                        "WHERE target_environment = %s"
                    ),
                    ("test",),
                ),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "WHERE target_environment = %s "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    ("test", 3, 0),
                ),
            ],
            id="target-environment-filter",
        ),
        pytest.param(
            {
                "state": None,
                "target_environment": None,
                "source_type": "specification",
                "family_key": None,
                "offset": 2,
                "limit": 4,
            },
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_promotion_request "
                        "WHERE source_type = %s"
                    ),
                    ("specification",),
                ),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "WHERE source_type = %s "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    ("specification", 4, 2),
                ),
            ],
            id="source-type-filter",
        ),
        pytest.param(
            {
                "state": None,
                "target_environment": None,
                "source_type": None,
                "family_key": "family-a",
                "offset": 0,
                "limit": 1,
            },
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_promotion_request "
                        "WHERE family_key = %s"
                    ),
                    ("family-a",),
                ),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "WHERE family_key = %s "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    ("family-a", 1, 0),
                ),
            ],
            id="family-key-filter",
        ),
        pytest.param(
            {
                "state": "promoted",
                "target_environment": "prod",
                "source_type": "decompositionRule",
                "family_key": "ps-1",
                "offset": 1,
                "limit": 2,
            },
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_promotion_request "
                        "WHERE state = %s AND target_environment = %s "
                        "AND source_type = %s AND family_key = %s"
                    ),
                    ("promoted", "prod", "decompositionRule", "ps-1"),
                ),
                (
                    (
                        f"SELECT {_PROMOTION_COLUMNS_TEXT} "
                        "FROM service_catalog_promotion_request "
                        "WHERE state = %s AND target_environment = %s "
                        "AND source_type = %s AND family_key = %s "
                        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
                    ),
                    ("promoted", "prod", "decompositionRule", "ps-1", 2, 1),
                ),
            ],
            id="all-filters",
        ),
    ],
)
def test_composed_statement_list_promotion_requests_are_byte_identical(
    kwargs: dict[str, Any], expected: list[tuple[str, tuple[Any, ...] | None]]
) -> None:
    """Task 8.4 (design §E.1(b) / §E.3): the count and page statements composed
    by ``count_from`` + ``select_from(..., limit_offset=True)`` equal the text
    captured before the migration, with every filter value bound."""
    fake = FakeDSQL()
    total, rows = promotions.list_promotion_requests(fake, **kwargs)
    assert total == 0
    assert rows == []
    assert fake.executed == expected
