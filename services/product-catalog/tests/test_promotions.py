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
from collections.abc import Sequence
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_catalog_fakedb import FakeDSQL
from product_catalog_principals import ADMIN, CATALOG_MANAGER, PM

from product_catalog import deps, promotions, router
from product_catalog.service_catalog_client import (
    ArchetypeView,
    ModifierView,
    ServiceCatalogClient,
)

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
    archetype: str | None = None,
    modifiers: list[dict[str, Any]] | None = None,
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
        "archetype_code": archetype,
        "modifiers": modifiers,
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


# --------------------------------------------------------------------------
# Task 6.3 — declaration on promotions (approval verbatim, rollback revalidated)
# --------------------------------------------------------------------------

#: A deployment-fixed endpoint that passes the client's allowlist (F-4).
VALID_ENDPOINT = (
    "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
    "/tmf-api/serviceCatalogManagement/v5"
)
ARCHETYPE_CODE = "managed-hardware-service"
#: The declaration carried by the promoted versions (normalised: sorted by
#: modifier code).
DECLARATION: list[dict[str, Any]] = [
    {"modifier": "delivery", "value": "onNet"},
    {"modifier": "install", "value": "self"},
]


def _archetype_view(
    *,
    code: str = ARCHETYPE_CODE,
    status: str = "active",
    applicable_modifiers: tuple[str, ...] = ("delivery", "install"),
) -> ArchetypeView:
    return ArchetypeView(
        code=code,
        status=status,
        applicable_modifiers=applicable_modifiers,
        ponr_milestone="Service activated",
    )


def _modifier_views(
    *,
    install_allowed: tuple[str, ...] = ("self", "pro"),
) -> tuple[ModifierView, ...]:
    return (
        ModifierView(
            code="delivery",
            status="active",
            value_type="enumerated",
            allowed_values=("onNet", "offNet", "partner", "external"),
        ),
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=install_allowed,
        ),
    )


class FakeRegistryClient:
    """Scripted ``ServiceCatalogPort`` for the promotion declaration tests."""

    def __init__(
        self,
        *,
        archetype: ArchetypeView | None = None,
        modifiers: tuple[ModifierView, ...] = (),
        raises: TmfApiError | None = None,
    ) -> None:
        self.archetype = archetype
        self.modifiers = modifiers
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        self.calls.append(
            {
                "method": "get_archetype",
                "code": code,
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.raises is not None:
            raise self.raises
        if self.archetype is not None and self.archetype.code == code:
            return self.archetype
        return None

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        self.calls.append(
            {
                "method": "list_active_modifiers",
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.modifiers


def _install_registry(client: FakeRegistryClient) -> FakeRegistryClient:
    deps.set_service_catalog_client(client)
    return client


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
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    _install_registry(
        FakeRegistryClient(
            archetype=_archetype_view(),
            modifiers=_modifier_views(),
        )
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
    # retired, leaving none active in the target environment, and the registry
    # is not consulted (nothing to revalidate).
    as_caller(CATALOG_MANAGER)
    registry = _install_registry(FakeRegistryClient())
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
    # No rollback point → no registry read.
    assert registry.calls == []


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


# --------------------------------------------------------------------------
# Composed-statement goldens (task 8.2, design §E.1(a)/(b), §E.3)
# --------------------------------------------------------------------------
# Captured before the migration from the pre-migration constants and executed
# SQL; exact string equality is the byte-identity proof and the regression pin
# that the helper composition regenerates the same text. Values stay %s-bound.

_PROMO_COLUMNS_SQL = (
    "id, source_version_id, family_key, target_environment, state, requester_id, "
    "approver_id, reason, rejection_reason, rollback_point_version_id, "
    "applied_version_id, row_version, created_at, updated_at, decided_at, "
    "rolled_back_at"
)
_PROMO_SELECT_BASE_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request"
)
_PROMO_SELECT_BY_ID_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "WHERE id = %s"
)
_PROMO_COUNT_NO_FILTER_SQL = "SELECT COUNT(*) FROM product_promotion_request"
_PROMO_COUNT_STATE_SQL = (
    "SELECT COUNT(*) FROM product_promotion_request WHERE state = %s"
)
_PROMO_COUNT_TARGET_SQL = (
    "SELECT COUNT(*) FROM product_promotion_request WHERE target_environment = %s"
)
_PROMO_COUNT_FAMILY_SQL = (
    "SELECT COUNT(*) FROM product_promotion_request WHERE family_key = %s"
)
_PROMO_COUNT_ALL_SQL = (
    "SELECT COUNT(*) FROM product_promotion_request "
    "WHERE state = %s AND target_environment = %s AND family_key = %s"
)
_PROMO_LIST_NO_FILTER_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_PROMO_LIST_STATE_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "WHERE state = %s ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_PROMO_LIST_TARGET_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "WHERE target_environment = %s ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_PROMO_LIST_FAMILY_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "WHERE family_key = %s ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_PROMO_LIST_ALL_SQL = (
    "SELECT id, source_version_id, family_key, target_environment, state, "
    "requester_id, approver_id, reason, rejection_reason, "
    "rollback_point_version_id, applied_version_id, row_version, created_at, "
    "updated_at, decided_at, rolled_back_at FROM product_promotion_request "
    "WHERE state = %s AND target_environment = %s AND family_key = %s "
    "ORDER BY created_at DESC LIMIT %s OFFSET %s"
)


def test_promotion_columns_and_select_constants_goldens() -> None:
    assert promotions._PROMOTION_COLUMNS == (
        "id",
        "source_version_id",
        "family_key",
        "target_environment",
        "state",
        "requester_id",
        "approver_id",
        "reason",
        "rejection_reason",
        "rollback_point_version_id",
        "applied_version_id",
        "row_version",
        "created_at",
        "updated_at",
        "decided_at",
        "rolled_back_at",
    )
    assert promotions._PROMOTION_COLUMNS == tuple(_PROMO_COLUMNS_SQL.split(", "))
    assert promotions._SELECT_BASE == _PROMO_SELECT_BASE_SQL
    assert promotions._SELECT_PROMOTION_BY_ID == _PROMO_SELECT_BY_ID_SQL


def test_list_promotion_requests_paged_sql_goldens() -> None:
    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state=None,
        target_environment=None,
        family_key=None,
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        _PROMO_COUNT_NO_FILTER_SQL,
        _PROMO_LIST_NO_FILTER_SQL,
    ]
    assert conn.executed[0][1] == ()
    assert conn.executed[1][1] == (20, 5)

    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state="pendingApproval",
        target_environment=None,
        family_key=None,
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        _PROMO_COUNT_STATE_SQL,
        _PROMO_LIST_STATE_SQL,
    ]
    assert conn.executed[0][1] == ("pendingApproval",)
    assert conn.executed[1][1] == ("pendingApproval", 20, 5)

    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state=None,
        target_environment="test",
        family_key=None,
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        _PROMO_COUNT_TARGET_SQL,
        _PROMO_LIST_TARGET_SQL,
    ]
    assert conn.executed[0][1] == ("test",)
    assert conn.executed[1][1] == ("test", 20, 5)

    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state=None,
        target_environment=None,
        family_key="family-a",
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        _PROMO_COUNT_FAMILY_SQL,
        _PROMO_LIST_FAMILY_SQL,
    ]
    assert conn.executed[0][1] == ("family-a",)
    assert conn.executed[1][1] == ("family-a", 20, 5)

    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state="pendingApproval",
        target_environment="test",
        family_key="family-a",
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        _PROMO_COUNT_ALL_SQL,
        _PROMO_LIST_ALL_SQL,
    ]
    assert conn.executed[0][1] == ("pendingApproval", "test", "family-a")
    assert conn.executed[1][1] == ("pendingApproval", "test", "family-a", 20, 5)


def test_promotions_composes_sql_through_validated_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 8.2 (design §E.1(a)/(b) / ADR-0033): the migrated SELECTs and the
    paged list query are composed by the validated ``galaxy_common.db`` helpers
    with the fixed ``state``/``targetEnvironment``/``familyKey`` condition
    fragments, in order — no hand-built f-string/concatenation SQL reaches the
    executor."""
    real_select = getattr(promotions, "select_from", None)
    real_count = getattr(promotions, "count_from", None)
    assert callable(real_select), "promotions does not compose via select_from"
    assert callable(real_count), "promotions does not compose via count_from"

    select_calls: list[
        tuple[
            tuple[str, ...],
            str,
            tuple[str, ...],
            tuple[str, ...],
            bool,
        ]
    ] = []
    count_calls: list[tuple[str, tuple[str, ...]]] = []

    def spy_select(
        columns: Sequence[str],
        table: str,
        *,
        where: Sequence[str] | None = None,
        order_by: Sequence[str] | None = None,
        limit_offset: bool = False,
    ) -> str:
        select_calls.append(
            (
                tuple(columns),
                table,
                tuple(where or ()),
                tuple(order_by or ()),
                limit_offset,
            )
        )
        return real_select(
            columns,
            table,
            where=where,
            order_by=order_by,
            limit_offset=limit_offset,
        )

    def spy_count(table: str, *, where: Sequence[str] | None = None) -> str:
        count_calls.append((table, tuple(where or ())))
        return real_count(table, where=where)

    monkeypatch.setattr(promotions, "select_from", spy_select)
    monkeypatch.setattr(promotions, "count_from", spy_count)

    conn = FakeDSQL()
    promotions.list_promotion_requests(
        conn,
        state="pendingApproval",
        target_environment="test",
        family_key="family-a",
        offset=0,
        limit=10,
    )

    assert count_calls == [
        (
            "product_promotion_request",
            ("state = %s", "target_environment = %s", "family_key = %s"),
        ),
    ]
    assert select_calls == [
        (
            tuple(promotions._PROMOTION_COLUMNS),
            "product_promotion_request",
            ("state = %s", "target_environment = %s", "family_key = %s"),
            ("created_at DESC",),
            True,
        ),
    ]


def test_approve_copies_declaration_verbatim_with_no_registry_read(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: approval copies the declaration into the target
    # environment unchanged, with zero registry reads (VS-ADV-1 residual).
    as_caller(ADMIN)
    source_id = _seed_spec(
        dsql,
        environment="dev",
        lifecycle_status="active",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    registry = _install_registry(
        FakeRegistryClient(
            archetype=_archetype_view(),
            modifiers=_modifier_views(),
        )
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    applied_id = _body(result)["appliedVersionId"]
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert applied["archetype_code"] == ARCHETYPE_CODE
    assert applied["modifiers"] == DECLARATION
    # Approval never consults the registry (VS-ADV-1).
    assert registry.calls == []


def test_rollback_restores_predecessor_declaration(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: rollback succeeds when the rollback point declaration is
    # valid — the registry is consulted first (forwarding the caller's token),
    # the restored predecessor reports its original declaration, and exactly
    # one PromotionStateChangeEvent is published.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)
    registry = _install_registry(
        FakeRegistryClient(
            archetype=_archetype_view(),
            modifiers=_modifier_views(),
        )
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            headers={
                "Authorization": "Bearer token-rollback",
                "X-Correlation-Id": "corr-rb",
                "traceparent": (
                    "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
                ),
            },
            body={"reason": "wrong characteristic default"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "rolledBack"
    rollback_point = next(
        r for r in dsql.tables["product_specification"] if r["id"] == rollback_point_id
    )
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert rollback_point["lifecycle_status"] == "active"
    assert applied["lifecycle_status"] == "retired"
    assert rollback_point["archetype_code"] == ARCHETYPE_CODE
    assert rollback_point["modifiers"] == DECLARATION
    # The registry was consulted with the caller's forwarded token.
    assert registry.calls
    assert registry.calls[0]["method"] == "get_archetype"
    assert registry.calls[0]["code"] == ARCHETYPE_CODE
    assert registry.calls[0]["authorization"] == "Bearer token-rollback"
    assert registry.calls[0]["correlation_id"] == "corr-rb"
    assert registry.calls[0]["traceparent"] == (
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    )
    # Exactly one PromotionStateChangeEvent (rolledBack).
    promo_events = [
        envelope
        for envelope in publisher.published
        if "promotionRequest" in envelope["data"]["event"]
    ]
    assert len(promo_events) == 1
    assert promo_events[0]["data"]["event"]["promotionRequest"]["state"] == "rolledBack"


def test_rollback_refuses_stale_rollback_point(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: rollback refuses a stale rollback point — `self` was
    # removed from the allowed values of `install`: 409 StaleDeclaration
    # naming `install` and `self`, promotion/versions unchanged, no event or
    # audit.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)
    _install_registry(
        FakeRegistryClient(
            archetype=_archetype_view(),
            modifiers=_modifier_views(install_allowed=("pro",)),
        )
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "restore previous"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["reason"] == "StaleDeclaration"
    assert "install" in body["message"]
    assert "self" in body["message"]
    # Promotion, rollback point and promoted version are unchanged.
    promotion = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert promotion["state"] == "promoted"
    rollback_point = next(
        r for r in dsql.tables["product_specification"] if r["id"] == rollback_point_id
    )
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert rollback_point["lifecycle_status"] == "retired"
    assert applied["lifecycle_status"] == "active"
    # No event and no audit record.
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_rollback_refuses_rollback_point_with_retired_archetype(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # The declaration revalidation also refuses a retired archetype: 409
    # StaleDeclaration naming the archetype and its state, nothing changed.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)
    _install_registry(
        FakeRegistryClient(
            archetype=_archetype_view(status="retired"),
            modifiers=_modifier_views(),
        )
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "restore previous"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["reason"] == "StaleDeclaration"
    assert "managed-hardware-service" in body["message"]
    assert "retired" in body["message"]
    promotion = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert promotion["state"] == "promoted"
    rollback_point = next(
        r for r in dsql.tables["product_specification"] if r["id"] == rollback_point_id
    )
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert rollback_point["lifecycle_status"] == "retired"
    assert applied["lifecycle_status"] == "active"
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_rollback_state_guard_precedes_registry_read(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # State guards run before the registry read: an already rolled-back
    # request is a 409 AlreadyRolledBack even when the registry is down.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id, _applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)
    dsql.tables[PROMOTION_TABLE][0]["state"] = "rolledBack"
    registry = _install_registry(
        FakeRegistryClient(
            raises=TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="UpstreamUnavailable",
                message="the archetype and modifier registry is unavailable",
            )
        )
    )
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
    assert registry.calls == []


def test_rollback_peer_failure_fails_closed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Spec scenario: an unreachable registry fails the rollback closed — the
    # real bounded client maps a transport timeout to 503 UpstreamUnavailable
    # naming the registry; state unchanged, no event or audit.
    as_caller(CATALOG_MANAGER)
    rollback_point_id = _seed_spec(
        dsql,
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
        archetype=ARCHETYPE_CODE,
        modifiers=list(DECLARATION),
    )
    request_id, applied_id, _ = _seed_promoted(dsql, rollback_point=rollback_point_id)

    def failing_factory(host: str, port: int, timeout: float) -> Any:
        raise TimeoutError("timed out")

    deps.set_service_catalog_client(
        ServiceCatalogClient(
            parameter_resolver=lambda name: VALID_ENDPOINT,
            connection_factory=failing_factory,
        )
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "rollback"),
            body={"reason": "restore previous"},
        ),
        None,
    )
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "UpstreamUnavailable"
    assert "archetype and modifier registry" in body["message"]
    promotion = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert promotion["state"] == "promoted"
    rollback_point = next(
        r for r in dsql.tables["product_specification"] if r["id"] == rollback_point_id
    )
    applied = next(
        r for r in dsql.tables["product_specification"] if r["id"] == applied_id
    )
    assert rollback_point["lifecycle_status"] == "retired"
    assert applied["lifecycle_status"] == "active"
    assert publisher.published == []
    assert _audit_rows(dsql) == []
