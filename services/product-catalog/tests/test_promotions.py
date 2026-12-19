"""Unit tests for add-catalog-effective-dates-and-promotion tasks 6.1/6.2/6.3:
the product-catalog promotion-request handlers.

Driven through the router with the in-memory DSQL, the fake policy client and
the fake hub publisher — no AWS. Covers the create/cancel/list/get paths
(6.1), the approve/reject + atomic apply (6.2) and the rollback (6.3), the
fail-closed Cedar decisions, the state-machine guards and the transactional
outbox publication.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.testing import make_api_event
from product_catalog_principals import ADMIN, CATALOG_MANAGER, PM

from product_catalog import router

BASE = "/tmf-api/productCatalogManagement/v5"
PROMOTIONS = f"{BASE}/promotionRequest"
AUDIT_TABLE = "product_catalog_audit_record"
PROMOTION_TABLE = "product_promotion_request"
GUARD_TABLE = "product_promotion_family_guard"


def _promotion_item(id_: str) -> str:
    return f"{PROMOTIONS}/{id_}"


def _action(id_: str, action: str) -> str:
    return f"{PROMOTIONS}/{id_}/{action}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_spec(
    dsql: Any,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    version_number: int = 1,
    environment: str = "dev",
    lifecycle_status: str = "active",
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": spec_id,
        "family_key": family_key,
        "family_name": "Family A",
        "version_number": version_number,
        "name": "Spec A",
        "description": "desc",
        "lifecycle_status": lifecycle_status,
        "environment": environment,
        "created_at": "2026-12-05T10:00:00+00:00",
        "updated_at": "2026-12-05T10:00:00+00:00",
    }
    if valid_from is not None:
        row["valid_from"] = valid_from
    if valid_to is not None:
        row["valid_to"] = valid_to
    dsql.seed("product_specification", [row])
    return spec_id


def _seed_promotion(
    dsql: Any,
    *,
    request_id: str | None = None,
    family_key: str = "family-a",
    source_version_id: str,
    target_environment: str = "test",
    state: str = "pendingApproval",
    requester_id: str = "cm-sub",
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


def _promotion_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(PROMOTION_TABLE, []))


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


# --------------------------------------------------------------------------
# Task 6.1 — create / cancel / list / get
# --------------------------------------------------------------------------


def test_create_promotion_request_succeeds(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    # Spec scenario: a catalog manager raises a promotion for an active dev
    # version → 201 pendingApproval + one PromotionStateChangeEvent.
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-1", "X-Correlation-Id": "corr-p"},
        body={
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
            "reason": "new bundle pricing",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "pendingApproval"
    assert body["targetEnvironment"] == "test"
    assert body["sourceVersionId"] == source_id
    assert body["requesterId"] == "cm-sub"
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


def test_create_promotion_requires_idempotency_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        body={"sourceVersionId": source_id, "targetEnvironment": "test"},
    )
    result = router.handler(event, None)
    # Idempotency-Key is required on create → the handler rejects without it.
    assert result["statusCode"] == 400
    assert _promotion_rows(dsql) == []


def test_create_unknown_source_returns_404(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-2"},
        body={
            "sourceVersionId": str(uuid.uuid4()),
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    assert _promotion_rows(dsql) == []


def test_create_non_active_source_returns_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # TM-02: a draft/test/retired source is a 409 StateConflict.
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-3"},
        body={
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _promotion_rows(dsql) == []


def test_create_non_next_environment_returns_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # dev → prod is not a next-environment move → 400.
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, environment="dev")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-4"},
        body={
            "sourceVersionId": source_id,
            "targetEnvironment": "prod",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _promotion_rows(dsql) == []


def test_create_pending_exists_returns_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # A same-family pending request blocks new ones (409 PendingPromotionExists).
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    _seed_promotion(dsql, source_version_id=source_id, state="pendingApproval")
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-5"},
        body={
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "PendingPromotionExists"


def test_create_cedar_deny_returns_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(PM)  # no catalogManager role
    vp.decision = "EXPLICIT_DENY"
    source_id = _seed_spec(dsql)
    event = make_api_event(
        method="POST",
        path=PROMOTIONS,
        headers={"Idempotency-Key": "promo-6"},
        body={
            "sourceVersionId": source_id,
            "targetEnvironment": "test",
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403
    assert _promotion_rows(dsql) == []


def test_cancel_by_requester_succeeds(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="cm-sub"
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
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)  # not the requester
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="cm-sub"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 403
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"


def test_cancel_non_pending_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql,
        source_version_id=source_id,
        requester_id="cm-sub",
        state="promoted",
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotPendingApproval"


def test_list_and_get_promotion_requests(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    # List (auth-only read, no Cedar call).
    result = router.handler(make_api_event(method="GET", path=PROMOTIONS), None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 1
    assert items[0]["id"] == request_id
    assert result["headers"]["x-total-count"] == "1"
    # Get one.
    result = router.handler(
        make_api_event(method="GET", path=_promotion_item(request_id)), None
    )
    assert result["statusCode"] == 200
    assert _body(result)["id"] == request_id
    # List filtered by state.
    result = router.handler(
        make_api_event(
            method="GET", path=PROMOTIONS, query_string="state=pendingApproval"
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 1


def test_get_unknown_promotion_returns_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=_promotion_item(str(uuid.uuid4()))), None
    )
    assert result["statusCode"] == 404


def test_create_idempotency_replay_returns_original(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # A duplicate submission with the same Idempotency-Key returns the original
    # result and creates exactly one request.
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    body = {
        "sourceVersionId": source_id,
        "targetEnvironment": "test",
        "reason": "raise it",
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


def test_cancel_then_approve_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    # A cancelled request can no longer be approved (409 NotPendingApproval).
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, requester_id="cm-sub"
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


# --------------------------------------------------------------------------
# Task 6.2 — approve / reject + atomic apply
# --------------------------------------------------------------------------


def test_approve_applies_promotion_atomically(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: an admin approves a pending request → the source + children
    # are copied into test as active, the request reaches promoted, and the
    # PromotionStateChangeEvent + version state events are published.
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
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
    applied = next(
        r
        for r in dsql.tables["product_specification"]
        if r["id"] == body["appliedVersionId"]
    )
    assert applied["environment"] == "test"
    assert applied["lifecycle_status"] == "active"
    assert applied["version_number"] == 1
    # The source is untouched (still active in dev).
    source = next(
        r for r in dsql.tables["product_specification"] if r["id"] == source_id
    )
    assert source["lifecycle_status"] == "active"
    assert source["environment"] == "dev"
    # Events: PromotionStateChangeEvent (promoted) + applied version (active).
    event_payloads = [e["data"]["event"] for e in publisher.published]
    states = [
        ev["productSpecification"]["lifecycleStatus"]
        for ev in event_payloads
        if "productSpecification" in ev
    ]
    assert "active" in states
    promo_events = [ev for ev in event_payloads if "promotionRequest" in ev]
    assert len(promo_events) == 1
    assert promo_events[0]["promotionRequest"]["state"] == "promoted"


def test_approve_retires_predecessor_as_rollback_point(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # An existing active version in the target env is retired and recorded as
    # the rollback point.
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
    predecessor = next(
        r for r in dsql.tables["product_specification"] if r["id"] == predecessor_id
    )
    assert predecessor["lifecycle_status"] == "retired"


def test_approve_non_admin_returns_403(as_caller: Any, dsql: Any, vp: Any) -> None:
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


def test_approve_self_approval_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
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


def test_approve_not_pending_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id, state="promoted")
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "NotPendingApproval"


def test_approve_source_not_active_returns_409(
    as_caller: Any, dsql: Any, vp: Any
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


def test_approve_source_expired_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    # TM-04: the source's validTo must not have passed.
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


def test_reject_succeeds(as_caller: Any, dsql: Any, vp: Any, publisher: Any) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql)
    request_id = _seed_promotion(dsql, source_version_id=source_id)
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "reject"),
            body={"reason": "needs re-pricing"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "rejected"
    assert body["rejectionReason"] == "needs re-pricing"
    assert len(publisher.published) == 1


def test_reject_without_reason_returns_400(as_caller: Any, dsql: Any, vp: Any) -> None:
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


def test_reject_self_returns_409(as_caller: Any, dsql: Any, vp: Any) -> None:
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
# Task 6.3 — rollback
# --------------------------------------------------------------------------


def _seed_promoted(
    dsql: Any,
    *,
    family_key: str = "family-a",
    target_environment: str = "test",
    requester_id: str = "cm-sub",
    applied_env: str = "test",
    applied_status: str = "active",
    rollback_point: str | None = None,
) -> tuple[str, str, str | None]:
    """Seed a promoted request + its applied version (+ optional rollback point).

    Returns ``(request_id, applied_version_id, rollback_point_version_id)``.
    """
    source_id = _seed_spec(dsql, family_key=family_key, environment="dev")
    applied_id = _seed_spec(
        dsql,
        family_key=family_key,
        version_number=2,
        environment=applied_env,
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


def test_rollback_succeeds_swaps_versions(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: the rollback point becomes active again, the applied
    # version is retired, the request reaches rolledBack.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
    )
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)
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
    # The applied version is retired; the rollback point is active again.
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert applied["lifecycle_status"] == "retired"
    rollback_point = next(
        r for r in dsql.tables["product_specification"] if r["id"] == rollback_point_id
    )
    assert rollback_point["lifecycle_status"] == "active"


def test_rollback_first_promotion_leaves_no_active(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # No rollback point (the family's first promotion): the applied version is
    # retired, leaving none active in the target environment.
    as_caller(CATALOG_MANAGER)
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=None)
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "oops"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert applied["lifecycle_status"] == "retired"


def test_rollback_already_rolled_back_returns_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    request_id, _applied_id, _ = _seed_promoted(dsql)
    # Mark it rolledBack already.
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
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # An older promotion cannot be rolled back when a newer one exists.
    as_caller(CATALOG_MANAGER)
    request_id, applied_id, _ = _seed_promoted(dsql)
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
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert applied["lifecycle_status"] == "active"


def test_rollback_without_reason_returns_400(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    request_id, applied_id, _ = _seed_promoted(dsql)
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "rollback"), body={}),
        None,
    )
    assert result["statusCode"] == 400
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert applied["lifecycle_status"] == "active"


def test_rollback_applied_version_not_active_returns_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # TM-03: the expiry sweep already retired the applied version (its copied
    # validTo passed) → the swap is a 409 StateConflict, nothing changed.
    as_caller(CATALOG_MANAGER)
    request_id, _applied_id, _ = _seed_promoted(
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
