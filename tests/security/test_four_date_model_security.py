"""Security regression suite: add-four-date-model (task 6.4).

Exercised through the real routers/handlers over the contract WSGI harnesses
and the service fakes (no AWS, no network). The policy fakes mirror the
deployed Cedar policy set of ``infra/lib/identity-stack.ts`` and
``infra/lib/product-ordering-stack.ts`` (``adminFullAccess`` blanket,
``setProductOrderCommitmentDate`` for ``orderOperations`` only,
``manageProductOrder`` for the CPQ simulator M2M client only,
``viewOrchestrationData`` for ``orderOperations``/``integrationEngineer``, and
the PM ``manageProjectData`` assigned-customer scoping).

Covered:

- **PATCH authorization matrix** (threat T-1/T-2/I-1, ADR-0041): order
  operations and admin 200; a mixed patch denies order operations (needs
  ``manageProductOrder``) and still allows admin; the CPQ M2M client cannot set
  the commitment date; a PM-only caller is 403 with no data; missing token 401;
  policy outage 503; authorization is decided before the load (unknown id 403,
  not 404); no change/audit-as-change/outbox on any failure; a
  ``requestedCompletionDate`` change stays under ``manageProductOrder``; the
  offset timestamp is normalised to UTC and bare/naive/malformed dates are 400;
  a ``held``/final-state order is 409 (review-focus 3); a replay under the same
  ``Idempotency-Key`` publishes nothing; a description-only patch publishes
  nothing; allowed patches audit the actor and old/new dates.
- **Override authorization** (threat E-2/S-4, C-7/C-8): assigned PM 200,
  unassigned PM 403 with no item data, missing token 401, policy outage 503,
  missing ``Idempotency-Key`` 400, closed-payload rejections (whitespace-only
  reason, unknown key including a payload-supplied ``actor``) store nothing and
  publish nothing, and clearing with no active override is a 200 no-op.
  **Accepted residual A-1:** the override target is loaded before authorization
  (the delivered ``patchCustomerProject`` order), so an unassigned PM sees 404
  for a nonexistent id and 403 for an existing one; the 403 body carries no
  item data.
- **Plan read authorization** (threat I-4): a PM-role caller is 403 with no
  dates/basis/status; an unauthenticated caller is 401; a policy outage fails
  closed 503; the authorized read is 200.
- **No override reason or secret in any event body or log record** (threat
  I-5/I-6, advisory A-3): a sentinel override reason and a sentinel secret
  appear in no emitted envelope, outbox payload or captured log record.
- **The new consumer branch validates source/type/queue** (threat S-1/S-5,
  advisory A-4): unknown source, unknown type, wrong queue (orchestration event
  on the product-ordering queue), queue-component mismatch, unknown queue and
  malformed bodies are permanent acks with no write, no event and no claim;
  the coordinator also rejects the new attribute-change event when its source
  does not match the consuming queue's component.

Run (from the repository root)::

    uv run pytest tests/security/test_four_date_model_security.py tests/security/test_secret_scan_gate.py -q
"""

from __future__ import annotations

import json
import logging
import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import orchestration_wsgi as orch  # noqa: E402
import product_ordering_wsgi as po  # noqa: E402
import project_management_wsgi as pm  # noqa: E402

from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.events import EventSpec, build_envelope  # noqa: E402
from galaxy_common.policy import IsAuthorizedResult  # noqa: E402
from galaxy_common.scheduling_config import (  # noqa: E402
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import coordinator  # noqa: E402
from project_management import consumer  # noqa: E402

PO_BASE = "/tmf-api/productOrderingManagement/v5"
PO_COLLECTION = f"{PO_BASE}/productOrder"
ORCH_BASE = "/tmf-api/processFlowManagement/v4"
PM_BASE = "/tmf-api/projectManagement/v5"

TMF_ERROR_KEYS = {"code", "reason", "message", "status", "referenceError", "@type"}

#: Sentinel strings that must never appear in any emitted event body or log
#: record (threat I-5/I-6, advisory A-3).
SENTINEL_REASON = "SENTINEL-OVERRIDE-REASON-DO-NOT-LEAK-4a1f7c9e"
SENTINEL_SECRET = "SENTINEL-M2M-SECRET-DO-NOT-LEAK-9f86d081884c7d65"

#: The CPQ simulator's M2M client id (the manageProductOrder permit pins it).
CPQ_M2M_CLIENT_ID = "client-cpq-simulator-m2m"

PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = (
    "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
)
PLAN_ITEM_DATE_CHANGE = "galaxy.orchestration.PlanItemDateChangeEvent"
SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"

#: A user holding only the PM role, NOT assigned to customer c-1.
UNASSIGNED_PM = Caller(
    kind="user", subject="pm-four-date-unassigned", roles=("customerProjectManager",)
)
#: An authenticated admin user (adminFullAccess blanket).
ADMIN_USER = Caller(kind="user", subject="admin-four-date-sub", roles=("admin",))


# ===========================================================================
# Policy fakes mirroring the deployed Cedar policy set
# ===========================================================================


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


class PoCedarSemantics:
    """The deployed product-ordering Cedar semantics (identity/product-ordering
    stacks): admin blanket; ``setProductOrderCommitmentDate`` for User
    ``orderOperations``; ``manageProductOrder`` only for the CPQ M2M client.
    """

    def __init__(self, *, raises: Exception | None = None) -> None:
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
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        kind = str(principal.get("entityType"))
        entity_id = str(principal.get("entityId"))
        action_id = str(action.get("actionId"))
        roles = _roles(entities)

        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "setProductOrderCommitmentDate":
            if kind == "User" and "orderOperations" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        if action_id == "manageProductOrder":
            if kind == "Client" and entity_id == CPQ_M2M_CLIENT_ID:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    def action_ids(self) -> list[str]:
        return [str(call["action"]["actionId"]) for call in self.calls]


class PmCedarSemantics:
    """The deployed project-management ``manageProjectData`` semantics: admin
    blanket; User PM / order-operations scoped to assigned customers."""

    def __init__(self, *, raises: Exception | None = None) -> None:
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
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles = _roles(entities)
        assigned = {
            str(entry.get("string"))
            for entry in (context.get("assignedCustomers") or {}).get("set", [])
            if isinstance(entry, dict)
        }
        target_raw = context.get("targetCustomer")
        target = (
            str(target_raw.get("string"))
            if isinstance(target_raw, dict)
            else None
        )
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "manageProjectData":
            if kind != "User":
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if not (roles & {"customerProjectManager", "orderOperations"}):
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if target is not None and target in assigned:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    def action_ids(self) -> list[str]:
        return [str(call["action"]["actionId"]) for call in self.calls]


class OrchCedarSemantics:
    """The deployed orchestration read semantics: ``viewOrchestrationData``
    for User orderOperations or integrationEngineer; admin blanket; PM denied."""

    def __init__(self, *, raises: Exception | None = None) -> None:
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
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles = _roles(entities)
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "viewOrchestrationData":
            if kind == "User" and (
                "orderOperations" in roles or "integrationEngineer" in roles
            ):
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        if action_id == "orchestrationCommand":
            if kind == "User" and "orderOperations" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    def action_ids(self) -> list[str]:
        return [str(call["action"]["actionId"]) for call in self.calls]


# ===========================================================================
# Fixtures and helpers
# ===========================================================================


class _Defaults:
    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps({"defaultLeadTimeDays": 14, "atRiskWindowDays": 0})
        )


@pytest.fixture(autouse=True)
def scheduling_defaults() -> Iterator[None]:
    set_scheduling_defaults_reader(_Defaults())
    yield
    reset_scheduling_defaults_reader()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Iterator[None]:
    import boto3

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for table in (
            po.IDEMPOTENCY_TABLE,
            pm.IDEMPOTENCY_TABLE,
            orch.IDEMPOTENCY_TABLE,
        ):
            client.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    for table in (po.IDEMPOTENCY_TABLE, pm.IDEMPOTENCY_TABLE, orch.IDEMPOTENCY_TABLE):
        desc = client.describe_table(TableName=table)["Table"]
        key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
        start_key: dict[str, Any] | None = None
        while True:
            resp = client.scan(
                TableName=table,
                **({"ExclusiveStartKey": start_key} if start_key else {}),
            )
            for item in resp.get("Items", []):
                client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
            start_key = resp.get("LastEvaluatedKey")
            if not start_key:
                break


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> Iterator[None]:
    po.reset_harness()
    orch.reset_harness()
    pm.reset_harness()
    _clear_idempotency()
    yield


def _po_call(method: str, path: str, **kwargs: Any) -> Any:
    with po.caller_injection():
        return po.call(method, path, **kwargs)


def _pm_call(method: str, path: str, **kwargs: Any) -> Any:
    with pm.caller_injection():
        return pm.call(method, path, **kwargs)


def _orch_call(method: str, path: str, **kwargs: Any) -> Any:
    with orch.caller_injection():
        return orch.call(method, path, **kwargs)


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (result.status, result.body)
    assert isinstance(result.body, dict)
    assert set(result.body) <= TMF_ERROR_KEYS, result.body
    assert result.body.get("code") == str(status)
    assert result.body.get("reason")


def _assert_no_item_data(result: Any, *forbidden: str) -> None:
    assert isinstance(result.body, dict)
    for key in forbidden:
        assert key not in result.body, f"response leaks {key}"


def _rows(conn: Any, table: str) -> list[dict[str, Any]]:
    return list(conn.tables.get(table, []))


def _po_seed_order(
    *,
    state: str = "inProgress",
    expected_completion_date: Any = None,
    requested_completion_date: Any = "2027-03-31T00:00:00+00:00",
    description: Any = "original",
) -> str:
    order_id = str(uuid.uuid4())
    po.dsql().seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": "po-security-1",
                "state": state,
                "category": "enterprise",
                "description": description,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": requested_completion_date,
                "expected_completion_date": expected_completion_date,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2027-01-15T00:00:00+00:00",
                "updated_at": "2027-01-15T00:00:00+00:00",
            }
        ],
    )
    return order_id


def _po_patch(
    order_id: str,
    body: Any,
    *,
    headers: dict[str, Any] | None = None,
    key: str | None = None,
    correlation: str | None = None,
) -> Any:
    merged: dict[str, Any] = {"Content-Type": "application/merge-patch+json"}
    if key is not None:
        merged["Idempotency-Key"] = key
    if correlation is not None:
        merged["X-Correlation-Id"] = correlation
    if headers is not None:
        merged.update(headers)
    return _po_call("PATCH", f"{PO_COLLECTION}/{order_id}", headers=merged, json_body=body)


def _po_update_audit() -> list[dict[str, Any]]:
    return [
        row
        for row in _rows(po.dsql(), "audit_record")
        if row.get("action") == "update" and row.get("entity_type") == "productOrder"
    ]


def _po_outbox_count() -> int:
    return len(_rows(po.dsql(), "product_ordering_outbox"))


def _install_po_policy(raises: Exception | None = None) -> PoCedarSemantics:
    fake = PoCedarSemantics(raises=raises)
    po.deps.set_vp_client(fake)
    return fake


def _install_pm_policy(raises: Exception | None = None) -> PmCedarSemantics:
    fake = PmCedarSemantics(raises=raises)
    pm.deps.set_vp_client(fake)
    return fake


def _install_orch_policy(raises: Exception | None = None) -> OrchCedarSemantics:
    fake = OrchCedarSemantics(raises=raises)
    orch.deps.set_vp_client(fake)
    return fake


def _po_reset_caller(caller: Caller | None = None) -> None:
    po.set_caller(caller or po.ORDER_OPERATIONS_CALLER)


def _envelope(
    component: str,
    event_type: str,
    *,
    subject: str,
    order_id: str | None,
    event: dict[str, Any],
    correlation_id: str = "corr-sec-1",
) -> dict[str, Any]:
    prefix = f"galaxy.{component}."
    bare_type = (
        event_type[len(prefix) :] if event_type.startswith(prefix) else event_type
    )
    spec = EventSpec(
        component=component,
        event_type=bare_type,
        subject=subject,
        event=event,
        order_id=order_id,
    )
    return build_envelope(spec, correlation_id=correlation_id)


def _sqs_record(
    envelope_or_body: Any, consumer_id: str, *, message_id: str = "sec-m-1"
) -> dict[str, Any]:
    if isinstance(envelope_or_body, str):
        body = envelope_or_body
    else:
        body = json.dumps({"detail": envelope_or_body})
    return {
        "messageId": message_id,
        "body": body,
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": (
            f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
        ),
    }


def _pm_claims() -> set[str]:
    resource = pm.dedupe_client()
    table = resource.tables.get("galaxy-event-dedupe")
    if table is None:
        return set()
    return set(table.claims)


# ===========================================================================
# 1. PATCH authorization matrix
# ===========================================================================


def test_patch_order_operations_and_admin_can_set_the_committed_date() -> None:
    """Spec: "Order operations sets the committed date" + "An administrator
    sets the committed date". Allowed patches audit the actor and old/new."""
    for caller, is_admin in (
        (po.ORDER_OPERATIONS_CALLER, False),
        (ADMIN_USER, True),
    ):
        # fresh state per leg
        po.reset_harness()
        po.set_caller(caller)
        fake = _install_po_policy()
        order_id = _po_seed_order()
        result = _po_patch(
            order_id,
            {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
            correlation="corr-sec-foc",
        )
        assert result.status == 200, result.body
        assert result.body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
        assert len(po.published_envelopes()) == 1
        assert fake.action_ids() == ["setProductOrderCommitmentDate"]
        audit_rows = _po_update_audit()
        assert len(audit_rows) == 1
        assert audit_rows[0]["actor_id"] == caller.subject
        assert audit_rows[0]["actor_type"] == "human"
        assert audit_rows[0]["old_values"]["expectedCompletionDate"] is None
        assert (
            audit_rows[0]["new_values"]["expectedCompletionDate"]
            == "2027-02-20T00:00:00+00:00"
        )
        assert audit_rows[0]["correlation_id"] == "corr-sec-foc"


def test_patch_mixed_patch_denies_order_operations_and_allows_admin() -> None:
    """Threat T-1/C-1: a mixed patch (expectedCompletionDate + another field)
    needs BOTH actions — orderOperations lacks manageProductOrder, admin rides
    the blanket; nothing changes and no event is published on the denial."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    fake = _install_po_policy()
    order_id = _po_seed_order()
    before_outbox = _po_outbox_count()
    denied = _po_patch(
        order_id,
        {
            "expectedCompletionDate": "2027-02-20T00:00:00Z",
            "description": "smuggled change",
        },
    )
    _assert_tmf_error(denied, 403)
    _assert_no_item_data(
        denied, "expectedCompletionDate", "description", "requestedCompletionDate"
    )
    assert fake.action_ids() == [
        "setProductOrderCommitmentDate",
        "manageProductOrder",
    ]
    row = _rows(po.dsql(), "product_order")[0]
    assert row["expected_completion_date"] is None
    assert row["description"] == "original"
    assert po.published_envelopes() == []
    assert _po_outbox_count() == before_outbox
    assert _po_update_audit() == []

    # Admin: the blanket allows both actions; the patch applies with one event.
    po.reset_harness()
    po.set_caller(ADMIN_USER)
    fake_admin = _install_po_policy()
    order_id = _po_seed_order()
    allowed = _po_patch(
        order_id,
        {
            "expectedCompletionDate": "2027-02-20T00:00:00Z",
            "description": "admin change",
        },
    )
    assert allowed.status == 200, allowed.body
    assert allowed.body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
    assert allowed.body["description"] == "admin change"
    assert fake_admin.action_ids() == [
        "setProductOrderCommitmentDate",
        "manageProductOrder",
    ]
    assert len(po.published_envelopes()) == 1


def test_patch_cpq_m2m_client_cannot_set_the_commitment_date() -> None:
    """Threat E-1/T-1: the CPQ simulator M2M client holds manageProductOrder
    only — the dedicated commitment action is denied for a Client principal."""
    po.set_caller(po.CPQ_M2M_CALLER)
    fake = _install_po_policy()
    order_id = _po_seed_order()
    denied = _po_patch(order_id, {"expectedCompletionDate": "2027-02-20T00:00:00Z"})
    _assert_tmf_error(denied, 403)
    assert fake.action_ids() == ["setProductOrderCommitmentDate"]
    assert _rows(po.dsql(), "product_order")[0]["expected_completion_date"] is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0


def test_patch_role_only_caller_is_403_with_no_change_data_or_event() -> None:
    """Spec: "A caller without the role is forbidden". A caller holding only
    customerProjectManager is 403 with a TMF Error body, no data, no change,
    no audit-as-change and no event."""
    po.set_caller(po.PM_CALLER)
    fake = _install_po_policy()
    order_id = _po_seed_order()
    denied = _po_patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        correlation="corr-denied",
    )
    _assert_tmf_error(denied, 403)
    body_text = json.dumps(denied.body)
    for leaked in ("expectedCompletionDate", "requestedCompletionDate", "inProgress"):
        assert leaked not in body_text
    assert fake.action_ids() == ["setProductOrderCommitmentDate"]
    assert _rows(po.dsql(), "product_order")[0]["expected_completion_date"] is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0
    assert _po_update_audit() == []


def test_patch_authorization_is_decided_before_the_load() -> None:
    """Threat I-1: an unauthorized caller gets 403 for a nonexistent order id
    (never 404) — the decision runs before the load, so order existence is not
    disclosed."""
    po.set_caller(po.PM_CALLER)
    _install_po_policy()
    unknown = str(uuid.uuid4())
    result = _po_patch(unknown, {"expectedCompletionDate": "2027-02-20T00:00:00Z"})
    _assert_tmf_error(result, 403)
    assert _rows(po.dsql(), "product_order") == []


def test_patch_without_valid_token_is_401_tmf_error_no_event() -> None:
    """Spec: "An unauthenticated request is refused"."""
    _install_po_policy()
    order_id = _po_seed_order()
    result = _po_patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        headers={"Authorization": None},
    )
    _assert_tmf_error(result, 401)
    assert _rows(po.dsql(), "product_order")[0]["expected_completion_date"] is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0


def test_patch_policy_service_outage_fails_closed_503() -> None:
    """Spec: "Policy service unavailability fails closed"."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    fake = _install_po_policy(raises=RuntimeError("VP unavailable"))
    order_id = _po_seed_order()
    result = _po_patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        correlation="corr-outage",
    )
    _assert_tmf_error(result, 503)
    assert fake.action_ids() == ["setProductOrderCommitmentDate"]
    assert _rows(po.dsql(), "product_order")[0]["expected_completion_date"] is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0
    assert _po_update_audit() == []


def test_requested_completion_date_stays_under_manage_product_order() -> None:
    """Design D5: ``requestedCompletionDate`` keeps the delivered
    ``manageProductOrder`` authorization; orderOperations alone is denied, the
    CPQ M2M client succeeds and publishes one event."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    _install_po_policy()
    order_id = _po_seed_order()
    denied = _po_patch(
        order_id, {"requestedCompletionDate": "2027-04-15T00:00:00Z"}
    )
    _assert_tmf_error(denied, 403)
    assert _rows(po.dsql(), "product_order")[0]["requested_completion_date"] == (
        "2027-03-31T00:00:00+00:00"
    )
    assert po.published_envelopes() == []

    po.reset_harness()
    po.set_caller(po.CPQ_M2M_CALLER)
    fake = _install_po_policy()
    order_id = _po_seed_order()
    allowed = _po_patch(
        order_id,
        {"requestedCompletionDate": "2027-04-15T00:00:00Z"},
        correlation="corr-sec-req",
    )
    assert allowed.status == 200, allowed.body
    assert allowed.body["requestedCompletionDate"] == "2027-04-15T00:00:00+00:00"
    assert fake.action_ids() == ["manageProductOrder"]
    envelopes = po.published_envelopes()
    assert len(envelopes) == 1
    assert envelopes[0]["type"] == PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE
    assert envelopes[0]["data"]["event"]["productOrder"]["changedFields"] == [
        "requestedCompletionDate"
    ]


@pytest.mark.parametrize(
    "value",
    ["next week", "2027-02-20", "2027-02-20T00:00:00", 1760000000],
)
def test_patch_malformed_or_bare_date_is_400_with_no_event_or_change(
    value: Any,
) -> None:
    """Spec: "A malformed expected completion date is rejected" + review-focus
    2: a bare date or naive timestamp is refused with a TMF 400, nothing changes
    and no event is published."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    _install_po_policy()
    order_id = _po_seed_order()
    result = _po_patch(order_id, {"expectedCompletionDate": value})
    _assert_tmf_error(result, 400)
    assert _rows(po.dsql(), "product_order")[0]["expected_completion_date"] is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0


def test_patch_offset_timestamp_is_accepted_and_normalised_to_utc() -> None:
    """Review-focus 2: an offset timestamp is accepted and normalised to a UTC
    instant (the event carries the UTC instant)."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    _install_po_policy()
    order_id = _po_seed_order()
    result = _po_patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T02:00:00+02:00"},
        correlation="corr-offset",
    )
    assert result.status == 200, result.body
    assert result.body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
    envelopes = po.published_envelopes()
    assert len(envelopes) == 1
    assert (
        envelopes[0]["data"]["event"]["productOrder"]["expectedCompletionDate"]
        == "2027-02-20T00:00:00+00:00"
    )


@pytest.mark.parametrize("state", ["held", "completed", "cancelled"])
def test_patch_non_patchable_state_is_409_unchanged_and_no_event(state: str) -> None:
    """Spec: "A final-state order refuses the date change" + review-focus 3: a
    merge-patch for ``expectedCompletionDate`` on a ``held`` or final-state
    order returns 409 ``StateConflict`` with no change and no event."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    _install_po_policy()
    order_id = _po_seed_order(
        state=state, expected_completion_date="2027-02-10T00:00:00+00:00"
    )
    result = _po_patch(
        order_id,
        {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        correlation="corr-409",
    )
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "StateConflict"
    row = _rows(po.dsql(), "product_order")[0]
    assert row["expected_completion_date"] == "2027-02-10T00:00:00+00:00"
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0
    assert _po_update_audit() == []


def test_patch_replay_under_the_same_idempotency_key_publishes_no_second_event() -> (
    None
):
    """Spec: "A replay under the same Idempotency-Key publishes no second
    event"."""
    po.set_caller(po.ORDER_OPERATIONS_CALLER)
    _install_po_policy()
    order_id = _po_seed_order()
    with po.idempotency_table_env():
        first = _po_patch(
            order_id,
            {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
            key="sec-replay-1",
            correlation="corr-replay",
        )
        assert first.status == 200, first.body
        assert len(po.published_envelopes()) == 1
        assert len(_po_update_audit()) == 1
        replay = _po_patch(
            order_id,
            {"expectedCompletionDate": "2027-02-20T00:00:00Z"},
            key="sec-replay-1",
            correlation="corr-replay",
        )
        assert replay.status == 200, replay.body
        assert replay.body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
        assert len(po.published_envelopes()) == 1
        assert len(_po_update_audit()) == 1


def test_patch_description_only_publishes_nothing() -> None:
    """Spec: "A patch that changes no date publishes nothing" (admin caller —
    description is under manageProductOrder)."""
    po.set_caller(ADMIN_USER)
    _install_po_policy()
    order_id = _po_seed_order()
    result = _po_patch(order_id, {"description": "no date change"})
    assert result.status == 200, result.body
    assert result.body["description"] == "no date change"
    assert result.body.get("expectedCompletionDate") is None
    assert po.published_envelopes() == []
    assert _po_outbox_count() == 0
    assert len(_po_update_audit()) == 1


# ===========================================================================
# 2. Forecast-override authorization
# ===========================================================================


def _override_headers(key: str = "sec-override-1", correlation: str = "corr-sec-1") -> dict[str, str]:
    return {"Idempotency-Key": key, "X-Correlation-Id": correlation}


def test_override_assigned_pm_is_allowed_and_scoped_to_assigned_customer() -> None:
    """Spec: "A PM overrides the forecast with a reason and the status
    updates" — an assigned PM (seeded assignment to c-1) is allowed; the
    decision carries targetCustomer c-1 and assignedCustomers."""
    pm.set_caller(pm.PM_CALLER)
    fake = _install_pm_policy()
    body = {"forecastDate": "2027-02-05T00:00:00Z", "reason": "vendor confirmed"}
    with pm.idempotency_table_env():
        result = _pm_call(
            "PUT",
            f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
            headers=_override_headers("sec-assigned-1"),
            json_body=body,
        )
    assert result.status == 200, result.body
    assert result.body["forecastOverridden"] is True
    assert result.body["forecastOverride"]["actor"] == pm.PM_CALLER.subject
    assert fake.action_ids() == ["manageProjectData"]
    call = fake.calls[-1]
    target = call["context"].get("targetCustomer")
    target_value = target.get("string") if isinstance(target, dict) else target
    assert target_value == "c-1"
    assigned = {
        entry.get("string")
        for entry in (call["context"].get("assignedCustomers") or {}).get("set", [])
        if isinstance(entry, dict)
    }
    assert "c-1" in assigned
    assert len(pm.published_envelopes()) == 1
    assert pm.published_envelopes()[0]["type"] == MILESTONE_STATE_CHANGE


def test_override_unassigned_pm_is_403_with_no_item_data_no_override_no_event() -> (
    None
):
    """Spec: "An unassigned project manager is refused" — 403 TMF Error with
    no item data, no override stored and no event (threat E-2)."""
    pm.set_caller(UNASSIGNED_PM)
    fake = _install_pm_policy()
    body = {"forecastDate": "2027-02-05T00:00:00Z", "reason": "vendor confirmed"}
    with pm.idempotency_table_env():
        result = _pm_call(
            "PUT",
            f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
            headers=_override_headers("sec-unassigned-1"),
            json_body=body,
        )
    _assert_tmf_error(result, 403)
    _assert_no_item_data(
        result,
        "name",
        "dueDate",
        "forecastDate",
        "derivedStatus",
        "forecastOverride",
        "requestedDate",
        "slaBasisDate",
    )
    assert fake.action_ids() == ["manageProjectData"]
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert milestone.get("forecast_override_date") is None
    assert milestone.get("forecast_override_reason") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []
    assert not any(str(pm.MS_A_ID) in claim for claim in _pm_claims())


def test_override_unknown_target_is_404_before_403_accepted_residual_a1() -> None:
    """Accepted residual A-1: the target is loaded before authorization (the
    delivered ``patchCustomerProject`` order), so an authenticated unassigned
    PM sees 404 for a nonexistent id and 403 for an existing one. The residual
    is accepted (UUIDv4 ids make enumeration impractical) and the 403 body
    carries no item data (asserted above)."""
    pm.set_caller(UNASSIGNED_PM)
    _install_pm_policy()
    unknown = str(uuid.uuid4())
    with pm.idempotency_table_env():
        result = _pm_call(
            "PUT",
            f"{PM_BASE}/milestone/{unknown}/forecastOverride",
            headers=_override_headers("sec-unknown-1"),
            json_body={
                "forecastDate": "2027-02-05T00:00:00Z",
                "reason": "vendor confirmed",
            },
        )
    _assert_tmf_error(result, 404)
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []


def test_override_without_token_is_401_tmf_error() -> None:
    """Spec: "An unauthenticated override is refused"."""
    _install_pm_policy()
    result = _pm_call(
        "PUT",
        f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
        headers={"Authorization": None, "Idempotency-Key": "sec-noauth-1"},
        json_body={"forecastDate": "2027-02-05T00:00:00Z", "reason": "vendor"},
    )
    _assert_tmf_error(result, 401)
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert milestone.get("forecast_override_date") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []


def test_override_policy_outage_fails_closed_503() -> None:
    """Fail closed: policy service unavailable → 503 TMF Error, no override,
    no event."""
    pm.set_caller(pm.PM_CALLER)
    fake = _install_pm_policy(raises=RuntimeError("VP timeout"))
    with pm.idempotency_table_env():
        result = _pm_call(
            "PUT",
            f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
            headers=_override_headers("sec-outage-1"),
            json_body={"forecastDate": "2027-02-05T00:00:00Z", "reason": "vendor"},
        )
    _assert_tmf_error(result, 503)
    assert fake.action_ids() == ["manageProjectData"]
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert milestone.get("forecast_override_date") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []


def test_override_requires_idempotency_key() -> None:
    """Command idempotency: the four override routes require
    ``Idempotency-Key`` (missing → 400 TMF, nothing stored, no event)."""
    pm.set_caller(pm.PM_CALLER)
    _install_pm_policy()
    result = _pm_call(
        "PUT",
        f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
        headers={"X-Correlation-Id": "corr-no-key"},
        json_body={"forecastDate": "2027-02-05T00:00:00Z", "reason": "vendor"},
    )
    _assert_tmf_error(result, 400)
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert milestone.get("forecast_override_date") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []


@pytest.mark.parametrize(
    "body",
    [
        {"forecastDate": "2027-02-05T00:00:00Z"},  # missing reason
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": "   "},  # whitespace-only
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": "x" * 501},  # > 500
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": "bad\x07reason"},  # control char
        {"forecastDate": "2027-02-05"},  # bare date
        # S-4: a payload-supplied actor is an unknown key (closed payload).
        {
            "forecastDate": "2027-02-05T00:00:00Z",
            "reason": "vendor",
            "actor": "attacker",
        },
    ],
)
def test_override_closed_payload_rejections_store_nothing_and_publish_nothing(
    body: dict[str, Any],
) -> None:
    """Review-focus 4 + C-7/C-8 + S-4: a whitespace-only reason (and the other
    closed-payload violations) is 400 with a TMF Error body, stores no override,
    writes no audit entry and publishes no event."""
    pm.set_caller(pm.PM_CALLER)
    _install_pm_policy()
    with pm.idempotency_table_env():
        result = _pm_call(
            "PUT",
            f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
            headers=_override_headers(f"sec-bad-{uuid.uuid4()}"),
            json_body=body,
        )
    _assert_tmf_error(result, 400)
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert milestone.get("forecast_override_date") is None
    assert milestone.get("forecast_override_reason") is None
    assert milestone.get("forecast_override_actor") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []
    assert _rows(pm.dsql(), "project_audit_record") == []


def test_override_clear_with_no_active_override_is_200_noop_no_event() -> None:
    """Review-focus 4: clearing an override that does not exist returns 200
    with the resource unchanged, writes no audit entry and publishes no event."""
    pm.set_caller(pm.PM_CALLER)
    _install_pm_policy()
    with pm.idempotency_table_env():
        result = _pm_call(
            "DELETE",
            f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
            headers=_override_headers("sec-clear-noop-1"),
        )
    assert result.status == 200, result.body
    assert result.body["forecastOverridden"] is False
    assert result.body.get("forecastOverride") is None
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_outbox") == []
    assert _rows(pm.dsql(), "project_audit_record") == []


def test_override_reason_and_secret_never_appear_in_events_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Threat I-5/I-6 + advisory A-3: the override reason (untrusted free
    text, may carry PII) and a secret never appear in an emitted event body,
    outbox payload or log record. The audit record still carries the reason
    (the accountability path); authorized reads expose it (A-3 forward
    constraint for the portal/agent renderers)."""
    pm.set_caller(pm.PM_CALLER)
    _install_pm_policy()
    # Application log level (INFO): the assertion is about emitted log records,
    # not third-party botocore DEBUG transport traces of the idempotency store.
    with caplog.at_level(logging.INFO):
        with pm.idempotency_table_env():
            result = _pm_call(
                "PUT",
                f"{PM_BASE}/milestone/{pm.MS_A_ID}/forecastOverride",
                headers=_override_headers(
                    "sec-reason-1", "corr-sec-reason"
                ),
                json_body={
                    "forecastDate": "2027-02-05T00:00:00Z",
                    "reason": SENTINEL_REASON,
                },
            )
    assert result.status == 200, result.body
    assert result.body["forecastOverride"]["reason"] == SENTINEL_REASON

    envelopes = pm.published_envelopes()
    assert len(envelopes) == 1
    serialized_events = json.dumps(envelopes)
    assert SENTINEL_REASON not in serialized_events
    assert SENTINEL_SECRET not in serialized_events
    assert SENTINEL_REASON not in json.dumps(
        _rows(pm.dsql(), "project_outbox"), default=str
    )
    for record in caplog.records:
        message = record.getMessage()
        assert SENTINEL_REASON not in message
        assert SENTINEL_REASON not in repr(record.msg)
        assert SENTINEL_REASON not in str(record.__dict__)
        assert SENTINEL_SECRET not in message
        assert SENTINEL_SECRET not in repr(record.msg)

    audit_rows = _rows(pm.dsql(), "project_audit_record")
    assert any(
        SENTINEL_REASON in json.dumps(row.get("context"))
        for row in audit_rows
    ), "the audit trail records the override reason"


# ===========================================================================
# 3. Plan read authorization
# ===========================================================================


def test_plan_read_by_pm_role_caller_is_403_with_no_dates_or_status() -> None:
    """Spec: "A caller without orchestration read authorization is refused"
    (threat I-4): 403 TMF Error body, no dates, basis or status disclosed."""
    orch.set_caller(orch.PM_CALLER)
    _install_orch_policy()
    job = _orch_call("GET", f"{ORCH_BASE}/job/{orch.ITEM_ID}")
    _assert_tmf_error(job, 403)
    _assert_no_item_data(
        job,
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "atRisk",
        "overdue",
        "jeopardy",
    )
    flow = _orch_call("GET", f"{ORCH_BASE}/processFlow/{orch.PLAN_ID}")
    _assert_tmf_error(flow, 403)
    _assert_no_item_data(flow, "items", "leadTimeDays", "acceptanceDate")


def test_plan_read_without_token_is_401_with_no_item_data() -> None:
    """Spec: "An unauthenticated plan read is refused"."""
    _install_orch_policy()
    job = _orch_call(
        "GET",
        f"{ORCH_BASE}/job/{orch.ITEM_ID}",
        headers={"Authorization": None},
    )
    _assert_tmf_error(job, 401)
    _assert_no_item_data(
        job,
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "derivedStatus",
        "atRisk",
        "overdue",
    )


def test_plan_read_policy_outage_fails_closed_503_no_data() -> None:
    """Threat I-4/fail closed: policy service unavailable → 503 TMF Error, no
    item data."""
    orch.set_caller(orch.ORDER_OPERATIONS_CALLER)
    fake = _install_orch_policy(raises=RuntimeError("VP unavailable"))
    job = _orch_call("GET", f"{ORCH_BASE}/job/{orch.ITEM_ID}")
    _assert_tmf_error(job, 503)
    assert fake.calls, "the policy decision was attempted"
    _assert_no_item_data(job, "requestedDate", "derivedStatus", "jeopardy")


def test_plan_read_authorized_caller_gets_the_dates_basis_and_status() -> None:
    """Spec: "Reading a plan item returns dates, basis and derived status" —
    an order-operations caller reads the item."""
    orch.set_caller(orch.ORDER_OPERATIONS_CALLER)
    fake = _install_orch_policy()
    job = _orch_call("GET", f"{ORCH_BASE}/job/{orch.ITEM_ID}")
    assert job.status == 200, job.body
    for field in (
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "atRisk",
        "overdue",
        "jeopardy",
    ):
        assert field in job.body, f"the job read lacks {field}"
    assert fake.action_ids() == ["viewOrchestrationData"]


# ===========================================================================
# 3b. Derived dates and overdue cannot be entered by a caller
# ===========================================================================


def test_direct_date_entry_on_a_plan_item_is_refused_no_change_no_event() -> None:
    """Spec: "Direct date entry is refused" — no command accepts
    ``requestedDate``/``committedDate``/``forecastDate``/``actualDate`` on a
    plan item: the closed amendment command rejects the keys with a TMF-shaped
    400 and a PATCH on the job route is a TMF 404; the item is unchanged and
    no event is published."""
    orch.set_caller(orch.ORDER_OPERATIONS_CALLER)
    _install_orch_policy()
    item = next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["id"]) == orch.ITEM_ID
    )
    before = {
        key: item.get(key)
        for key in (
            "requested_date",
            "committed_date",
            "forecast_date",
            "actual_date",
            "sla_basis_date",
        )
    }
    outbox_before = len(_rows(orch.dsql(), "orchestration_outbox"))
    with orch.idempotency_table_env():
        result = _orch_call(
            "POST",
            f"{ORCH_BASE}/processFlow/{orch.PLAN_ID}/amendment",
            headers={"Idempotency-Key": "sec-direct-date-1"},
            json_body={
                "revisionRef": "rev-direct",
                "requestedDate": "2027-03-31T00:00:00Z",
                "forecastDate": "2027-02-25T00:00:00Z",
                "actualDate": "2027-02-10T00:00:00Z",
            },
        )
    _assert_tmf_error(result, 400)
    assert "requestedDate" in (result.body.get("message") or "")
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == outbox_before
    assert orch.published_envelopes() == []
    after = next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["id"]) == orch.ITEM_ID
    )
    assert {key: after.get(key) for key in before} == before

    # There is no PATCH route on a job: the method is a TMF 404.
    patched = _orch_call(
        "PATCH",
        f"{ORCH_BASE}/job/{orch.ITEM_ID}",
        json_body={"actualDate": "2027-02-10T00:00:00Z"},
    )
    _assert_tmf_error(patched, 404)
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == outbox_before
    assert orch.published_envelopes() == []


def test_overdue_cannot_be_entered_by_a_caller() -> None:
    """Spec: "Overdue cannot be entered" — a command carrying an overdue flag
    or overdue date is rejected with a TMF-shaped error and the item is
    unchanged."""
    orch.set_caller(orch.ORDER_OPERATIONS_CALLER)
    _install_orch_policy()
    item = next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["id"]) == orch.ITEM_ID
    )
    before = {
        key: item.get(key) for key in ("overdue", "derived_status")
    }
    outbox_before = len(_rows(orch.dsql(), "orchestration_outbox"))
    with orch.idempotency_table_env():
        result = _orch_call(
            "POST",
            f"{ORCH_BASE}/processFlow/{orch.PLAN_ID}/amendment",
            headers={"Idempotency-Key": "sec-overdue-1"},
            json_body={
                "revisionRef": "rev-overdue",
                "overdue": True,
                "overdueDate": "2027-02-21T00:00:00Z",
            },
        )
    _assert_tmf_error(result, 400)
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == outbox_before
    assert orch.published_envelopes() == []
    after = next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["id"]) == orch.ITEM_ID
    )
    assert {key: after.get(key) for key in before} == before


def test_direct_date_entry_on_a_milestone_is_refused_no_change_no_event() -> None:
    """Spec: "Direct entry of requested, committed or actual dates is
    refused" — milestone and site service have no PATCH route; the request is
    a TMF-shaped error, the dates are unchanged and no event is published."""
    pm.set_caller(pm.ADMIN_CALLER)
    _install_pm_policy()
    milestone = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    before = {
        key: milestone.get(key)
        for key in ("requested_date", "committed_date", "actual_date")
    }
    outbox_before = len(_rows(pm.dsql(), "project_outbox"))
    result = _pm_call(
        "PATCH",
        f"{PM_BASE}/milestone/{pm.MS_A_ID}",
        json_body={
            "requestedDate": "2027-03-31T00:00:00Z",
            "committedDate": "2027-02-20T00:00:00Z",
            "actualDate": "2027-02-10T00:00:00Z",
        },
    )
    _assert_tmf_error(result, 404)
    assert len(_rows(pm.dsql(), "project_outbox")) == outbox_before
    assert pm.published_envelopes() == []
    after = next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == str(pm.MS_A_ID)
    )
    assert {key: after.get(key) for key in before} == before

    site_service = _pm_call(
        "PATCH",
        f"{PM_BASE}/siteService/{pm.OI_1_ID}",
        json_body={
            "requestedDate": "2027-03-31T00:00:00Z",
            "actualDate": "2027-02-10T00:00:00Z",
        },
    )
    _assert_tmf_error(site_service, 404)
    assert pm.published_envelopes() == []
    assert len(_rows(pm.dsql(), "project_outbox")) == outbox_before


# ===========================================================================
# 4. Consumer branch validation (source / type / queue)
# ===========================================================================


def _valid_orchestration_date_change(*, event_id: str | None = None) -> dict[str, Any]:
    envelope = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject="plan-item-a1",
        order_id="po-1",
        event={
            "planItem": {
                "id": "plan-item-a1",
                "planId": "plan-1",
                "productOrderItemId": "oi-1",
            }
        },
        correlation_id="corr-sec-consumer",
    )
    if event_id is not None:
        envelope["id"] = event_id
        envelope["data"]["eventId"] = event_id
    return envelope


def _assert_permanent_ack_no_side_effect(
    record: dict[str, Any], *, outbox_before: int, claims_before: set[str]
) -> None:
    result = consumer.handler({"Records": [record]}, None)
    assert result["batchItemFailures"] == []
    assert len(_rows(pm.dsql(), "project_outbox")) == outbox_before
    assert pm.published_envelopes() == []
    assert _pm_claims() == claims_before


def test_consumer_rejects_unknown_orchestration_source_type_and_wrong_queue() -> None:
    """Advisory A-4 / C-4 / S-1: the orchestration branch validates the
    consuming queue's component, ``detail.source`` and the known type set; an
    unknown source/type, the wrong queue or the product-ordering queue carrying
    an orchestration event is a permanent ack with no write, no event and no
    claim."""
    outbox_before = len(_rows(pm.dsql(), "project_outbox"))
    claims_before = _pm_claims()

    # 1. Wrong source for the orchestration queue.
    wrong_source = _valid_orchestration_date_change()
    wrong_source["source"] = "urn:galaxy:product-ordering"
    _assert_permanent_ack_no_side_effect(
        _sqs_record(wrong_source, "project-management-orch", message_id="sec-1"),
        outbox_before=outbox_before,
        claims_before=claims_before,
    )

    # 2. Unknown orchestration type on the orchestration queue.
    unknown_type = _valid_orchestration_date_change()
    unknown_type["type"] = "galaxy.orchestration.NotARealEvent"
    unknown_type["data"]["eventType"] = "NotARealEvent"
    _assert_permanent_ack_no_side_effect(
        _sqs_record(unknown_type, "project-management-orch", message_id="sec-2"),
        outbox_before=outbox_before,
        claims_before=claims_before,
    )

    # 3. An orchestration event on the product-ordering queue (queue-component
    # mismatch) — never falls through to the legacy branch.
    on_wrong_queue = _valid_orchestration_date_change()
    _assert_permanent_ack_no_side_effect(
        _sqs_record(on_wrong_queue, "project-management", message_id="sec-3"),
        outbox_before=outbox_before,
        claims_before=claims_before,
    )

    # 4. An unknown delivery queue fails closed.
    unknown_queue = _sqs_record(
        _valid_orchestration_date_change(),
        "project-management-other",
        message_id="sec-4",
    )
    _assert_permanent_ack_no_side_effect(
        unknown_queue,
        outbox_before=outbox_before,
        claims_before=claims_before,
    )

    # 5. A malformed body is a permanent ack.
    malformed = _sqs_record("{not-json", "project-management-orch", message_id="sec-5")
    _assert_permanent_ack_no_side_effect(
        malformed,
        outbox_before=outbox_before,
        claims_before=claims_before,
    )

    # 6. A missing eventSourceARN fails closed.
    no_queue = _sqs_record(
        _valid_orchestration_date_change(), "project-management-orch", message_id="sec-6"
    )
    no_queue.pop("eventSourceARN")
    _assert_permanent_ack_no_side_effect(
        no_queue,
        outbox_before=outbox_before,
        claims_before=claims_before,
    )


def test_consumer_orchestration_branch_maps_by_order_and_item_pair_only() -> None:
    """C-5: an unknown productOrderItemId is a permanent ack with no write, no
    event and no claim; the message is never dropped silently."""
    outbox_before = len(_rows(pm.dsql(), "project_outbox"))
    claims_before = _pm_claims()
    unknown_item = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject="plan-item-unknown",
        order_id="po-1",
        event={
            "planItem": {
                "id": "plan-item-unknown",
                "planId": "plan-1",
                "productOrderItemId": "does-not-exist",
            }
        },
    )
    _assert_permanent_ack_no_side_effect(
        _sqs_record(
            unknown_item, "project-management-orch", message_id="sec-7"
        ),
        outbox_before=outbox_before,
        claims_before=claims_before,
    )
    assert _sqs_record(unknown_item, "project-management-orch", message_id="sec-7")


def test_coordinator_rejects_the_new_attribute_event_when_source_mismatches_queue() -> (
    None
):
    """TM-ORCH-04 / C-3: the new ``ProductOrderAttributeValueChangeEvent`` is
    accepted only on the product-ordering queue; the wrong source or queue is a
    permanent ack with no write and no event."""
    orch.set_caller(orch.ORDER_OPERATIONS_CALLER)
    _install_orch_policy()
    outbox_before = len(_rows(orch.dsql(), "orchestration_outbox"))
    pulse_before = len(orch.published_envelopes())
    attribute = _envelope(
        "product-ordering",
        PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE,
        subject=orch.PRODUCT_ORDER_ID,
        order_id=orch.PRODUCT_ORDER_ID,
        event={
            "productOrder": {
                "id": orch.PRODUCT_ORDER_ID,
                "expectedCompletionDate": "2027-02-20T00:00:00Z",
                "requestedCompletionDate": "2027-03-31T00:00:00Z",
                "changedFields": ["expectedCompletionDate"],
            }
        },
    )
    # Wrong queue for this source (the service-order queue expects
    # urn:galaxy:service-ordering).
    wrong_queue = _sqs_record(attribute, "orchestration-so", message_id="sec-o-1")
    result = coordinator.handler({"Records": [wrong_queue]}, None)
    assert result["batchItemFailures"] == []
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == outbox_before
    assert len(orch.published_envelopes()) == pulse_before

    # Source spoof: the type is known for product-ordering, but the envelope
    # claims another source.
    spoofed = {**attribute, "id": str(uuid.uuid4())}
    spoofed["data"] = {**attribute["data"], "eventId": spoofed["id"]}
    spoofed["source"] = "urn:galaxy:service-ordering"
    wrong_source = _sqs_record(spoofed, "orchestration-po", message_id="sec-o-2")
    result = coordinator.handler({"Records": [wrong_source]}, None)
    assert result["batchItemFailures"] == []
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == outbox_before
    assert len(orch.published_envelopes()) == pulse_before
