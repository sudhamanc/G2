"""Test-hardening suite (task group 10) for add-catalog-effective-dates-and-promotion —
product-catalog promotion surface.

Independent of the backend build's ``test_promotions.py``: these tests pin the
exit-criteria legs the handoff assigns to the test stage —

- **TM-01 fail-closed context pin (10.2):** every authoring evaluation carries
  ``context.environment`` (the create payload's environment, or the read-only
  pre-read), so the ``has``-guarded dev-only forbid can fire; promotion
  create/cancel carry the pinned ``"dev"`` constant. Asserted from the VP
  client's recorded context (integration level). The wrapper's missing-key →
  503 is pinned in ``packages/py-common/tests/test_policy.py`` and the policy
  text in ``infra/test/product-catalog-stack.test.ts``.
- **Approval-time ``validFrom`` gate (spec scenarios "Approval is blocked while
  validFrom is in the future" / "A future validFrom blocks application"):**
  409 ``NotYetEffective`` naming the date, request stays ``pendingApproval``,
  no target version, no event.
- **Promotion event envelope invariants (10.4):** exactly one
  ``PromotionStateChangeEvent`` per state change (creation, approval,
  rejection, cancellation, rollback) — subject = request id, ``correlationid``
  present, **no** ``orderid``, ``data.eventId`` == envelope ``id``.
- **Rejected attempts publish nothing (10.4):** a 403 approval attempt leaves
  no outbox row and no published envelope for the request.

Run: ``uv run pytest services/product-catalog/tests/test_pc_promotion_hardening.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_catalog_principals import ADMIN, CATALOG_MANAGER

from product_catalog import deps, router
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

BASE = "/tmf-api/productCatalogManagement/v5"
PROMOTIONS = f"{BASE}/promotionRequest"
PROMOTION_TABLE = "product_promotion_request"
OUTBOX_TABLE = "product_catalog_outbox"
AUDIT_TABLE = "product_catalog_audit_record"
PROMOTION_EVENT_TYPE = "galaxy.product-catalog.PromotionStateChangeEvent"

FUTURE = "2999-01-01T00:00:00+00:00"

#: A valid declaration for the registry fake (add-archetype-registry task 6.5).
ARCHETYPE_CODE = "managed-hardware-service"


def _declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "install", "value": "self"},
    ]


def _archetype_view() -> ArchetypeView:
    return ArchetypeView(
        code=ARCHETYPE_CODE,
        status="active",
        applicable_modifiers=("delivery", "install"),
        ponr_milestone="Service activated",
    )


def _modifier_views() -> tuple[ModifierView, ...]:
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
            allowed_values=("self", "pro", "takeover", "none"),
        ),
    )


class FakeRegistryClient:
    """Registry fake supplying the views the declaration validation reads."""

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        if code == ARCHETYPE_CODE:
            return _archetype_view()
        return None

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        return _modifier_views()


@pytest.fixture
def registry() -> FakeRegistryClient:
    client = FakeRegistryClient()
    deps.set_service_catalog_client(client)
    return client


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
        "archetype_code": ARCHETYPE_CODE,
        "modifiers": _declaration(),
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
    applied_version_id: str | None = None,
    rollback_point_version_id: str | None = None,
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
                "approver_id": None,
                "reason": "raise it",
                "rejection_reason": None,
                "rollback_point_version_id": rollback_point_version_id,
                "applied_version_id": applied_version_id,
                "row_version": 0,
                "created_at": "2026-12-14T10:00:00+00:00",
                "updated_at": "2026-12-14T10:00:00+00:00",
                "decided_at": None,
                "rolled_back_at": None,
            }
        ],
    )
    return request_id


def _promotion_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(PROMOTION_TABLE, []))


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(OUTBOX_TABLE, []))


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _promotion_envelopes(publisher: Any) -> list[dict[str, Any]]:
    """The published envelopes whose event payload is a promotionRequest."""
    return [
        env
        for env in publisher.published
        if "promotionRequest" in env.get("data", {}).get("event", {})
    ]


def _assert_promotion_envelope_invariants(
    envelope: dict[str, Any], request_id: str
) -> None:
    """The asyncapi envelope invariants for a PromotionStateChangeEvent."""
    assert envelope["type"] == PROMOTION_EVENT_TYPE
    assert envelope["subject"] == request_id
    assert envelope["correlationid"], "correlationid extension must be present"
    assert "orderid" not in envelope, "a promotion event carries no orderid"
    assert envelope["data"]["eventId"] == envelope["id"]


# ---------------------------------------------------------------------------
# 10.2 — TM-01 fail-closed context pin (integration level)
# ---------------------------------------------------------------------------


def test_tm01_create_authoring_context_carries_environment(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeRegistryClient,
) -> None:
    """A create evaluation attaches the payload's environment to the VP context
    (the ``has``-guarded forbid needs the key; TM-01 defense-in-depth)."""
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productSpecification",
            headers={"Idempotency-Key": "tm01-create", "X-Correlation-Id": "corr-tm01"},
            body={
                "name": "TM-01 spec",
                "familyName": "tm01-family",
                "environment": "dev",
                "archetype": ARCHETYPE_CODE,
                "modifiers": _declaration(),
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    # Every recorded VP decision for the authoring action carried the key.
    authoring = [
        c for c in vp.calls if c["action"]["actionId"] == "manageProductSpecification"
    ]
    assert authoring, "the create must evaluate the authoring action"
    for call in authoring:
        assert "environment" in call["context"], (
            "TM-01: an authoring evaluation without context.environment must never "
            "reach the policy service"
        )
        assert call["context"]["environment"] in ({"string": "dev"}, "dev")


def test_tm01_promotion_create_context_is_the_dev_constant(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    """Promotion create/cancel evaluate with the pinned ``"dev"`` context
    constant (design › Handlers route table; ADR-0026 decision 2)."""
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "tm01-promo", "X-Correlation-Id": "corr-tm01p"},
            body={
                "sourceVersionId": source_id,
                "targetEnvironment": "test",
                "reason": "r",
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    authoring = [
        c for c in vp.calls if c["action"]["actionId"] == "manageProductSpecification"
    ]
    assert authoring
    for call in authoring:
        assert call["context"].get("environment") in (
            {"string": "dev"},
            "dev",
        ), "promotion create evaluates with the pinned dev constant"


# ---------------------------------------------------------------------------
# Approval-time validFrom gate (spec scenarios S25 / S34)
# ---------------------------------------------------------------------------


def test_approve_blocked_while_valid_from_future_returns_409_not_yet_effective(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Spec: 'Approval is blocked while validFrom is in the future' /
    'A future validFrom blocks application' — 409 NotYetEffective naming the
    date, request stays pendingApproval, no target version, no event."""
    as_caller(ADMIN)
    source_id = _seed_spec(
        dsql, environment="dev", lifecycle_status="active", valid_from=FUTURE
    )
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["reason"] == "NotYetEffective"
    assert FUTURE[:10] in body.get("message", ""), "the error names the validFrom date"
    # The request stays pendingApproval; nothing was applied.
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    # No version landed in test, no event, no audit row.
    test_versions = [
        r for r in dsql.tables["product_specification"] if r["environment"] == "test"
    ]
    assert not test_versions
    assert _promotion_envelopes(publisher) == []
    assert _outbox_rows(dsql) == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# 10.4 — Promotion event envelope invariants, exactly one per state change
# ---------------------------------------------------------------------------


def test_event_creation_publishes_exactly_one_invariant_envelope(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "ev-create", "X-Correlation-Id": "corr-ev"},
            body={
                "sourceVersionId": source_id,
                "targetEnvironment": "test",
                "reason": "r",
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    request_id = _body(result)["id"]
    envelopes = _promotion_envelopes(publisher)
    assert len(envelopes) == 1, "exactly one PromotionStateChangeEvent per state change"
    _assert_promotion_envelope_invariants(envelopes[0], request_id)
    assert (
        envelopes[0]["data"]["event"]["promotionRequest"]["state"] == "pendingApproval"
    )


def test_event_approval_publishes_promoted_envelope_with_invariants(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "promoted"
    # The apply also emits the applied version's active state-change event.
    spec_states = [
        env["data"]["event"]["productSpecification"]["lifecycleStatus"]
        for env in publisher.published
        if "productSpecification" in env.get("data", {}).get("event", {})
    ]
    assert "active" in spec_states


def test_event_apply_emits_applied_active_and_predecessor_retired(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Spec: 'An approved promotion applies the configuration to the target
    environment' — the apply emits the applied version's ``active`` state-change
    event AND the predecessor's ``retired`` state-change event (each exactly
    once), alongside the single PromotionStateChangeEvent."""
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    predecessor_id = _seed_spec(
        dsql,
        spec_id=str(uuid.uuid4()),
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="active",
    )
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    applied_id = _body(result)["appliedVersionId"]
    # Collect the productSpecification state-change events by (id, status).
    spec_events = [
        (
            env["data"]["event"]["productSpecification"]["id"],
            env["data"]["event"]["productSpecification"]["lifecycleStatus"],
        )
        for env in publisher.published
        if "productSpecification" in env.get("data", {}).get("event", {})
    ]
    assert (applied_id, "active") in spec_events, "the applied version emits active"
    assert (predecessor_id, "retired") in spec_events, (
        "the retired predecessor emits its retired state-change event"
    )
    # Each fires exactly once.
    assert spec_events.count((applied_id, "active")) == 1
    assert spec_events.count((predecessor_id, "retired")) == 1


def test_event_rejection_publishes_rejected_envelope_with_invariants(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "reject"),
            body={"reason": "needs re-pricing"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "rejected"


def test_event_cancellation_publishes_cancelled_envelope_with_invariants(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql,
        source_version_id=source_id,
        target_environment="test",
        requester_id="cm-sub",
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "cancelled"


def test_event_rollback_publishes_rolled_back_envelope_with_invariants(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    # A promoted promotion with a rollback point to restore.
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    predecessor_id = _seed_spec(
        dsql,
        spec_id=str(uuid.uuid4()),
        family_key="family-a",
        version_number=1,
        environment="test",
        lifecycle_status="retired",
    )
    applied_id = _seed_spec(
        dsql,
        spec_id=str(uuid.uuid4()),
        family_key="family-a",
        version_number=2,
        environment="test",
        lifecycle_status="active",
    )
    request_id = _seed_promotion(
        dsql,
        source_version_id=source_id,
        target_environment="test",
        state="promoted",
        applied_version_id=applied_id,
        rollback_point_version_id=predecessor_id,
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
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "rolledBack"


def test_rejected_approval_attempt_publishes_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Spec: 'A rejected approval attempt publishes nothing' — a 403 approval
    attempt leaves no outbox row and no published envelope for the request."""
    as_caller(CATALOG_MANAGER)  # not an admin → implicit deny (no permit policy)
    vp.decision = "EXPLICIT_DENY"
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 403
    # The request is untouched and nothing was written or published.
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    assert _promotion_envelopes(publisher) == []
    assert _outbox_rows(dsql) == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# 10.2 — VP-down fail-closed on every promotion mutation (reads keep working)
# ---------------------------------------------------------------------------


def test_vp_down_promotion_create_fails_closed_503(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """Threat-model TM-E1/TM-E2: a policy-service outage fails the authoring
    mutation closed — promotion create answers 503 PolicyServiceUnavailable and
    stores no request (fail-closed, never fail-open)."""
    as_caller(CATALOG_MANAGER)
    vp.raises = RuntimeError("VP unavailable")
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "vp-down-create"},
            body={
                "sourceVersionId": source_id,
                "targetEnvironment": "test",
                "reason": "r",
            },
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert _promotion_rows(dsql) == [], "a failed-closed create stores no request"
    assert _outbox_rows(dsql) == []


def test_vp_down_promotion_approve_fails_closed_503(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """A policy-service outage fails the approval closed — 503, the request stays
    pendingApproval, nothing applied or published."""
    as_caller(ADMIN)
    vp.raises = RuntimeError("VP unavailable")
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval", "the request stays pending"
    assert _promotion_envelopes(publisher) == []
    assert _outbox_rows(dsql) == []


def test_vp_down_promotion_read_still_works(as_caller: Any, dsql: Any, vp: Any) -> None:
    """Reads are auth-only (no Cedar decision), so a policy-service outage does
    not break them — the promotion collection still reads 200."""
    as_caller(CATALOG_MANAGER)
    vp.raises = RuntimeError("VP unavailable")
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    _seed_promotion(dsql, source_version_id=source_id, target_environment="test")
    result = router.handler(make_api_event(method="GET", path=PROMOTIONS), None)
    assert result["statusCode"] == 200, "auth-only reads keep working when VP is down"


def test_promotion_approval_is_audited(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Spec: 'A promotion approval is audited' — approving writes an audit record
    naming the approver as actor and the promotion request as target
    (``promotionApproved``), in addition to the applied version's
    ``promotionApplied`` record."""
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "approve"),
            headers={"X-Correlation-Id": "corr-audit-approve"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    actions = {row["action"] for row in _audit_rows(dsql)}
    assert "promotionApproved" in actions, "the approval itself is audited"
    approved = next(r for r in _audit_rows(dsql) if r["action"] == "promotionApproved")
    assert approved["entity_type"] == "promotionRequest"
    assert approved["entity_id"] == request_id
    assert approved["actor_id"] == "admin-sub", "the approver is the actor"
    assert approved["environment"] == "test", "the request is anchored to its target"
    assert "promotionApplied" in actions, "the applied configuration change is audited"
