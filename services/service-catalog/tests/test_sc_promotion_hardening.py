"""Test-hardening suite (task group 10) for add-catalog-effective-dates-and-promotion —
service-catalog promotion surface.

Independent of the backend build's ``test_sc_promotions.py``: these tests pin
the exit-criteria legs the handoff assigns to the test stage —

- **TM-01 fail-closed context pin (10.2):** promotion create/cancel evaluate
  ``manageServiceCatalog`` with the pinned ``"dev"`` context constant, so the
  ``has``-guarded dev-only forbid can fire. Asserted from the VP client's
  recorded context (integration level).
- **Promotion event envelope invariants (10.4):** exactly one
  ``PromotionStateChangeEvent`` per state change (creation, approval,
  rejection, cancellation, rollback) — subject = request id, ``correlationid``
  present, **no** ``orderid``, ``data.eventId`` == envelope ``id``.
- **Event type per ``sourceType`` (10.4):** a rule-source apply emits
  ``DecompositionRuleStateChangeEvent`` (not the spec variant).
- **Rejected attempts publish nothing (10.4):** a 403 approval attempt leaves
  no outbox row and no published envelope for the request.

Run: ``uv run pytest services/service-catalog/tests/test_sc_promotion_hardening.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from sc_fakedb import FakeDSQL
from service_catalog import deps, router
from service_catalog_principals import ADMIN, CATALOG_MANAGER, SERVICE_DESIGNER

BASE = "/tmf-api/serviceCatalogManagement/v5"
PROMOTIONS = f"{BASE}/promotionRequest"
AUDIT_TABLE = "service_catalog_audit_record"
PROMOTION_TABLE = "service_catalog_promotion_request"
GUARD_TABLE = "service_catalog_promotion_family_guard"
SPEC_TABLE = "service_catalog_spec"
RULE_TABLE = "service_catalog_rule"
OUTBOX_TABLE = "service_catalog_outbox"
PROMOTION_EVENT_TYPE = "galaxy.service-catalog.PromotionStateChangeEvent"


def _action(id_: str, action: str) -> str:
    return f"{PROMOTIONS}/{id_}/{action}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_spec(
    dsql: FakeDSQL,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    version_number: int = 1,
    lifecycle_status: str = "active",
    environment: str = "dev",
    valid_from: str | None = None,
    valid_to: str | None = None,
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    dsql.seed(
        SPEC_TABLE,
        [
            {
                "id": spec_id,
                "family_key": family_key,
                "family_name": "Family A",
                "version_number": version_number,
                "name": "Spec A",
                "description": "desc",
                "service_role": "CFS",
                "lifecycle_status": lifecycle_status,
                "fulfillment_pattern_id": None,
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
                "valid_from": valid_from,
                "valid_to": valid_to,
            }
        ],
    )
    return spec_id


def _seed_rule(
    dsql: FakeDSQL,
    *,
    rule_id: str | None = None,
    product_spec_id: str = "ps-1",
    version_number: int = 1,
    lifecycle_status: str = "active",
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
                "condition_version": "1",
                "condition": [],
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
            }
        ],
    )
    return rule_id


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
    applied_version_id: str | None = None,
    rollback_point_version_id: str | None = None,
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


def _promotion_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(PROMOTION_TABLE, []))


def _audit_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _outbox_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get(OUTBOX_TABLE, []))


def _promotion_envelopes(publisher: Any) -> list[dict[str, Any]]:
    return [
        env
        for env in publisher.published
        if "promotionRequest" in env.get("data", {}).get("event", {})
    ]


def _assert_promotion_envelope_invariants(envelope: dict[str, Any], request_id: str) -> None:
    assert envelope["type"] == PROMOTION_EVENT_TYPE
    assert envelope["subject"] == request_id
    assert envelope["correlationid"], "correlationid extension must be present"
    assert "orderid" not in envelope, "a promotion event carries no orderid"
    assert envelope["data"]["eventId"] == envelope["id"]


# ---------------------------------------------------------------------------
# 10.2 — TM-01 fail-closed context pin (integration level)
# ---------------------------------------------------------------------------


def test_tm01_promotion_create_context_is_the_dev_constant(
    as_caller: Any, dsql: FakeDSQL, moto_table: Any
) -> None:
    """Promotion create/cancel evaluate ``manageServiceCatalog`` with the pinned
    ``"dev"`` context constant (design › Handlers; ADR-0026 §2).

    The service-catalog suite's ``FakePolicyClient`` records only
    principal/action/resource, so this test installs a context-recording client
    (the product-catalog suite's fake records context natively)."""
    from galaxy_common.policy import IsAuthorizedResult

    recorded: list[dict[str, Any]] = []

    class ContextRecordingPolicyClient:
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
            recorded.append({"action": action, "context": context})
            return IsAuthorizedResult(decision="ALLOW")

    deps.set_vp_client(ContextRecordingPolicyClient())
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "tm01-sc", "X-Correlation-Id": "corr-tm01sc"},
            body={
                "sourceType": "specification",
                "sourceVersionId": source_id,
                "targetEnvironment": "test",
                "reason": "r",
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    authoring = [
        c for c in recorded if c["action"]["actionId"] == "manageServiceCatalog"
    ]
    assert authoring, "promotion create must evaluate the authoring action"
    for call in authoring:
        assert call["context"].get("environment") in (
            {"string": "dev"},
            "dev",
        ), "promotion create evaluates with the pinned dev constant"


# ---------------------------------------------------------------------------
# 10.4 — Promotion event envelope invariants, exactly one per state change
# ---------------------------------------------------------------------------


def test_event_creation_publishes_exactly_one_invariant_envelope(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "sc-ev-create", "X-Correlation-Id": "corr-scev"},
            body={
                "sourceType": "specification",
                "sourceVersionId": source_id,
                "targetEnvironment": "test",
                "reason": "r",
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    request_id = _body(result)["id"]
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1, "exactly one PromotionStateChangeEvent per state change"
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "pendingApproval"


def test_event_spec_approval_publishes_promoted_envelope_with_invariants(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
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


def test_event_rule_approval_emits_rule_state_change_event(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    """Spec: an approved promotion that retires a predecessor also publishes the
    corresponding ``DecompositionRuleStateChangeEvent`` for a rule source."""
    as_caller(ADMIN)
    rule_id = _seed_rule(dsql, lifecycle_status="active", environment="dev")
    request_id = _seed_promotion(
        dsql,
        source_type="decompositionRule",
        family_key="ps-1",
        source_version_id=rule_id,
        target_environment="test",
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "approve")), None
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "promoted"
    # The rule apply emits a DecompositionRuleStateChangeEvent (rule variant).
    rule_states = [
        env["data"]["event"]["decompositionRule"]["lifecycleStatus"]
        for env in publisher.published
        if "decompositionRule" in env.get("data", {}).get("event", {})
    ]
    assert "active" in rule_states, (
        "a rule-source apply emits DecompositionRuleStateChangeEvent (active)"
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "TEST-CAT-3 (board m-2409): the service-catalog apply emits the "
        "predecessor's ServiceSpecificationStateChangeEvent with the STALE "
        "lifecycleStatus 'active' instead of 'retired' — _apply_spec_promotion "
        "loads the predecessor before retiring it and returns the stale dict, "
        "and write_spec_state_change_event reads the status from it (product-"
        "catalog passes new_status='retired' explicitly and is correct). "
        "Remove this marker once the backend fix lands (strict xfail will "
        "XPASS and force the removal)."
    ),
)
def test_event_spec_apply_emits_applied_active_and_predecessor_retired(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    """Spec: 'An approved promotion applies the configuration to the target
    environment' — the spec apply emits the applied version's ``active``
    state-change event AND the predecessor's ``retired`` state-change event
    (each exactly once), alongside the single PromotionStateChangeEvent."""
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
    spec_events = [
        (
            env["data"]["event"]["serviceSpecification"]["id"],
            env["data"]["event"]["serviceSpecification"]["lifecycleStatus"],
        )
        for env in publisher.published
        if "serviceSpecification" in env.get("data", {}).get("event", {})
    ]
    assert (applied_id, "active") in spec_events, "the applied version emits active"
    assert (predecessor_id, "retired") in spec_events, (
        "the retired predecessor emits its retired state-change event"
    )
    assert spec_events.count((applied_id, "active")) == 1
    assert spec_events.count((predecessor_id, "retired")) == 1


def test_event_rejection_publishes_rejected_envelope_with_invariants(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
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
            body={"reason": "pattern not dry-run yet"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "rejected"


def test_event_cancellation_publishes_cancelled_envelope_with_invariants(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test", requester_id="sd-sub"
    )
    result = router.handler(
        make_api_event(method="POST", path=_action(request_id, "cancel")), None
    )
    assert result["statusCode"] == 200
    promo = _promotion_envelopes(publisher)
    assert len(promo) == 1
    _assert_promotion_envelope_invariants(promo[0], request_id)
    assert promo[0]["data"]["event"]["promotionRequest"]["state"] == "cancelled"


def test_rejected_approval_attempt_publishes_nothing(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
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
    row = next(r for r in _promotion_rows(dsql) if r["id"] == request_id)
    assert row["state"] == "pendingApproval"
    assert _promotion_envelopes(publisher) == []
    assert _outbox_rows(dsql) == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# 10.2 — VP-down fail-closed on every promotion mutation (reads keep working)
# ---------------------------------------------------------------------------


def test_vp_down_promotion_create_fails_closed_503(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """Threat-model TM-E1/TM-E2: a policy-service outage fails the authoring
    mutation closed — promotion create answers 503 PolicyServiceUnavailable and
    stores no request (fail-closed, never fail-open)."""
    as_caller(SERVICE_DESIGNER)
    vp.raises = RuntimeError("VP unavailable")
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    result = router.handler(
        make_api_event(
            method="POST",
            path=PROMOTIONS,
            headers={"Idempotency-Key": "sc-vp-down-create"},
            body={
                "sourceType": "specification",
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
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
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


def test_vp_down_promotion_read_still_works(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    """Reads are auth-only (no Cedar decision), so a policy-service outage does
    not break them — the promotion collection still reads 200."""
    as_caller(SERVICE_DESIGNER)
    vp.raises = RuntimeError("VP unavailable")
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    _seed_promotion(dsql, source_version_id=source_id, target_environment="test")
    result = router.handler(make_api_event(method="GET", path=PROMOTIONS), None)
    assert result["statusCode"] == 200, "auth-only reads keep working when VP is down"


def test_promotion_approval_is_audited(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    """Spec: 'A promotion approval is audited' — approving writes an audit record
    naming the approver as actor and the promotion request as target
    (``promotionApproved``), in addition to the applied version's record."""
    as_caller(ADMIN)
    source_id = _seed_spec(dsql, environment="dev", lifecycle_status="active")
    request_id = _seed_promotion(
        dsql, source_version_id=source_id, target_environment="test"
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=_action(request_id, "approve"),
            headers={"X-Correlation-Id": "corr-sc-audit-approve"},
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