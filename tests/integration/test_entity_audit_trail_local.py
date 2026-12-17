"""Local integration suite: the entity audit trail of add-entity-audit-trail
(task 8.3) — the real router + handler pipelines of all three components run
in-process over the contract WSGI harnesses, with the services' in-memory
DSQL fakes (the ``test_reference_data_local.py`` pattern — there is no local
DSQL container in this repository; the fakes enforce real rollback semantics
and the orchestration fake raises genuine ``SerializationFailure`` conflicts)
and moto for the DynamoDB idempotency data plane.

The deployed-dev legs are deploy-gated (task 10.2's smoke) and marked in the
traceability matrix; this is the local half.

Flows covered (each cites its spec scenario / threat-model item in the
matrix — ``factory/test-report.md``):

- **Atomicity (V-5 / T-3):** a failing audit INSERT fails the WHOLE
  state-change transaction — the order/task is not stored, no audit row, no
  silent gap (product-ordering + project-management legs).
- **OCC retry (V-5):** a serialization conflict on the audit INSERT retries
  the transaction and re-inserts the audit rows atomically — exactly one
  consistent trail (orchestration fallout-action leg, the fake's genuine
  ``SerializationFailure``).
- **Dedup (D4):** a replayed command under the same ``Idempotency-Key``
  (product-ordering sync intake, PM task creation, fallout action) yields
  exactly one entry; a claimed ``eventId`` redelivery yields no second entry
  and no state change (orchestration coordinator legs).
- **Existence checks (design › Handlers):** product-ordering row-known /
  audit-known (reject-only order by ``externalId``) / unknown → 404.
- **PM scoping end-to-end (I-1):** assigned caller 200, unassigned 403 with
  zero entries, collection row-filter holds.

Run (from the repository root)::

    uv run pytest tests/integration/test_entity_audit_trail_local.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import orchestration_wsgi as orch
import product_ordering_wsgi as po
import project_management_wsgi as pm

PO_BASE = "/tmf-api/productOrderingManagement/v5"
PM_BASE = "/tmf-api/projectManagement/v5"
ORCH_BASE = "/tmf-api/processFlowManagement/v4"

#: The harnesses set fake AWS credentials via ``os.environ.setdefault`` at
#: import (the ``test_reference_data_local.py`` precedent): scope the
#: pollution to this module so a combined run with the cloud suites keeps
#: real credentials for their own calls.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    yield
    for _k in _AWS_ENV_KEYS:
        if os.environ.get(_k) == "testing":
            os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Any:
    """One moto-backed DynamoDB with all three harnesses' idempotency tables.

    Each harness's ``idempotency_table_env()`` points the shared
    ``IDEMPOTENCY_TABLE_NAME`` at its own table for the wrapped block; the
    gateway resolves its persistence layer on first keyed use, so every
    service's first idempotent call below runs under its own table name.
    """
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


def _clear_idempotency(table: str) -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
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


def _audit_rows(conn: Any, table: str) -> list[dict[str, Any]]:
    return list(conn.tables.get(table, []))


def _po_order_body(external_id: str) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "category": "enterprise",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "productOrderItem": [
            {
                "id": "item-1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": po.ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 100}
                    ],
                },
            }
        ],
    }


# ---------------------------------------------------------------------------
# Atomicity (V-5 / T-3) — a failing audit INSERT fails the whole transaction
# ---------------------------------------------------------------------------


def test_product_ordering_audit_insert_failure_rolls_back_the_order() -> None:
    """V-5: when the audit INSERT fails, the whole state-change transaction
    fails closed — the order is NOT stored and no audit row exists (no
    partial trail, no silent gap)."""
    with po.idempotency_table_env(), po.caller_injection():
        po.reset_harness()
        _clear_idempotency(po.IDEMPOTENCY_TABLE)
        conn = po.dsql()
        conn._fail_on = "INSERT INTO audit_record"  # the fakedb's test hook
        result = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "atomic-1"},
            json_body=_po_order_body("po-atomic-1"),
        )
        assert result.status == 500, result.body  # contained — never exception text
        assert "DSQL unavailable" not in str(result.body)
        # The order was rolled back: no product_order row carries the
        # externalId, and the audit table holds nothing.
        orders = conn.tables.get("product_order", [])
        assert all(
            "po-atomic-1" not in str(row.get("external_id", "")) for row in orders
        )
        assert _audit_rows(conn, "audit_record") == []


def test_project_management_audit_insert_failure_rolls_back_the_task() -> None:
    """V-5 (project-management leg): a failing audit INSERT aborts the task
    creation — no task row, no audit row."""
    with pm.idempotency_table_env(), pm.caller_injection():
        pm.reset_harness()
        _clear_idempotency(pm.IDEMPOTENCY_TABLE)
        conn = pm.dsql()
        conn._fail_on = "INSERT INTO project_audit_record"
        result = pm.call(
            "POST",
            f"{PM_BASE}/projectTask",
            headers={"Idempotency-Key": "atomic-2"},
            json_body={
                "customerProjectId": str(pm.PROJ_A_ID),
                "title": "Atomicity probe",
                "owner": "pm-1",
            },
        )
        assert result.status == 500, result.body
        tasks = conn.tables.get("project_task", [])
        assert all(row.get("title") != "Atomicity probe" for row in tasks)
        assert _audit_rows(conn, "project_audit_record") == []


# ---------------------------------------------------------------------------
# OCC retry (V-5) — the audit rows re-insert atomically, one consistent trail
# ---------------------------------------------------------------------------


def test_orchestration_occ_retry_reinserts_the_audit_row_atomically() -> None:
    """V-5 (orchestration leg): a serialization conflict on the audit INSERT
    retries the transaction (the delivered ≤5-attempt wrapper) and the trail
    ends with exactly ONE retry entry and the item moved once."""

    with orch.idempotency_table_env(), orch.caller_injection():
        orch.reset_harness()
        _clear_idempotency(orch.IDEMPOTENCY_TABLE)
        conn = orch.dsql()
        orch.seed_fallout_state(conn, item_id=orch.ITEM_ID, task_id=orch.TASK_ID)
        # The FIRST attempt's audit INSERT hits a genuine SerializationFailure
        # (SQLSTATE 40001); the retry must re-run the whole transaction.
        conn.fail_with_conflict("INSERT INTO orchestration_audit_record", times=1)
        result = orch.call(
            "POST",
            f"{ORCH_BASE}/falloutTask/{orch.TASK_ID}/actions",
            headers={"Idempotency-Key": "occ-1"},
            json_body={"action": "retry", "comment": "Target recovered."},
        )
        assert result.status == 200, result.body
        rows = [
            r
            for r in _audit_rows(conn, "orchestration_audit_record")
            if r["action"] == "retry"
        ]
        assert len(rows) == 1  # exactly one — the retry did not double-write
        item = next(
            r
            for r in conn.tables.get("orchestration_plan_item", [])
            if r["id"] == orch.ITEM_ID
        )
        assert item["state"] == "running"  # the state change committed once


# ---------------------------------------------------------------------------
# Dedup (D4) — replays and redeliveries produce no second entry
# ---------------------------------------------------------------------------


def test_product_ordering_sync_replay_produces_one_create_entry() -> None:
    """Spec "A replayed submission does not duplicate the entry": the same
    ``Idempotency-Key`` returns the original result with exactly one
    ``create`` entry."""
    with po.idempotency_table_env(), po.caller_injection():
        po.reset_harness()
        _clear_idempotency(po.IDEMPOTENCY_TABLE)
        conn = po.dsql()
        body = _po_order_body("po-replay-1")
        first = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "replay-1"},
            json_body=body,
        )
        second = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "replay-1"},
            json_body=body,
        )
        assert first.status == 201, first.body
        assert second.status == 201
        assert second.body == first.body  # the original result
        creates = [
            r
            for r in _audit_rows(conn, "audit_record")
            if r["action"] == "create" and r["entity_id"] == "po-replay-1"
        ]
        assert len(creates) == 1


def test_project_management_task_replay_produces_one_create_entry() -> None:
    """Spec "An idempotent replay does not duplicate the entry" (PM leg)."""
    with pm.idempotency_table_env(), pm.caller_injection():
        pm.reset_harness()
        _clear_idempotency(pm.IDEMPOTENCY_TABLE)
        conn = pm.dsql()
        body = {
            "customerProjectId": str(pm.PROJ_A_ID),
            "title": "Replay probe",
            "owner": "pm-1",
        }
        first = pm.call(
            "POST",
            f"{PM_BASE}/projectTask",
            headers={"Idempotency-Key": "replay-2"},
            json_body=body,
        )
        second = pm.call(
            "POST",
            f"{PM_BASE}/projectTask",
            headers={"Idempotency-Key": "replay-2"},
            json_body=body,
        )
        assert first.status == 201, first.body
        assert second.body == first.body
        creates = [
            r
            for r in _audit_rows(conn, "project_audit_record")
            if r["action"] == "create"
        ]
        assert len(creates) == 1


def test_orchestration_fallout_replay_produces_one_retry_entry() -> None:
    """Spec "A replayed fallout action does not duplicate the entry" (the
    ``key-4`` scenario, integration level)."""
    with orch.idempotency_table_env(), orch.caller_injection():
        orch.reset_harness()
        _clear_idempotency(orch.IDEMPOTENCY_TABLE)
        conn = orch.dsql()
        orch.seed_fallout_state(conn, item_id=orch.ITEM_ID, task_id=orch.TASK_ID)
        event = {
            "action": "retry",
        }
        first = orch.call(
            "POST",
            f"{ORCH_BASE}/falloutTask/{orch.TASK_ID}/actions",
            headers={"Idempotency-Key": "key-4"},
            json_body=event,
        )
        second = orch.call(
            "POST",
            f"{ORCH_BASE}/falloutTask/{orch.TASK_ID}/actions",
            headers={"Idempotency-Key": "key-4"},
            json_body=event,
        )
        assert first.status == 200, first.body
        assert second.status == 200
        assert second.body == first.body
        retries = [
            r
            for r in _audit_rows(conn, "orchestration_audit_record")
            if r["action"] == "retry"
        ]
        assert len(retries) == 1


def test_orchestration_claimed_event_redelivery_produces_no_second_entry() -> None:
    """Spec "An event redelivery does not duplicate the entry": the
    coordinator's ``{consumer}#{eventId}`` claim stops the redelivery before
    any transaction — no second entry, no state change."""
    from orchestration import coordinator

    # No HTTP call — the coordinator runs without a JWT (system actor), so
    # no caller injection is needed here.
    orch.reset_harness()
    conn = orch.dsql()
    # The harness seeds ITEM_B waiting on ITEM_A (completed) and ITEM_C
    # pending on ITEM_B. Complete ITEM_B so ITEM_C becomes eligible — the
    # advance starts it (one entry).
    for row in conn.tables.get("orchestration_plan_item", []):
        if row["id"] == orch.ITEM_B_ID:
            row["state"] = "completed"
    outcome = coordinator._advance_plan(orch.PLAN_ID, correlation_id="corr-int-1")
    assert outcome.startswith("advanced:1"), outcome
    item_entries = [
        r
        for r in _audit_rows(conn, "orchestration_audit_record")
        if r["entity_type"] == "planItem"
    ]
    assert len(item_entries) == 1
    # The SAME event delivered again: the claim exists → skip.
    assert coordinator._claim_or_skip("evt-int-1") is True
    assert coordinator._claim_or_skip("evt-int-1") is False  # duplicate
    # A forced re-advance is a state-guard no-op — still one entry.
    coordinator._advance_plan(orch.PLAN_ID, correlation_id="corr-int-2")
    assert (
        len(
            [
                r
                for r in _audit_rows(conn, "orchestration_audit_record")
                if r["entity_type"] == "planItem"
            ]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Existence checks (design › Handlers) — row-known / audit-known / unknown
# ---------------------------------------------------------------------------


def test_product_ordering_existence_row_known_audit_known_unknown() -> None:
    """The product-ordering existence check: a stored order (row-known), a
    reject-only order found by ``externalId`` (audit-known) and an unknown
    entity (404)."""
    with po.idempotency_table_env(), po.caller_injection():
        po.reset_harness()
        _clear_idempotency(po.IDEMPOTENCY_TABLE)
        conn = po.dsql()
        created = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "exist-1"},
            json_body=_po_order_body("po-exists-1"),
        )
        assert created.status == 201, created.body
        # Row-known: the order exists as a row AND has trail data.
        row_known = po.call("GET", f"{PO_BASE}/auditRecord?entityId=po-exists-1")
        assert row_known.status == 200
        assert len(row_known.body) >= 1
        # Audit-known: a reject-only order (never stored) is found by its
        # externalId — the trail is reachable (design › Handlers).
        conn.seed(
            "audit_record",
            [
                {
                    "id": "audit-reject-only",
                    "entity_type": "productOrder",
                    "entity_id": "po-rejected-9",
                    "order_id": None,
                    "action": "reject",
                    "actor_id": "cpq-sim",
                    "actor_type": "system",
                    "correlation_id": "corr-reject",
                    "old_values": {},
                    "new_values": {},
                    "context": {"reasonCode": "CatalogVersionNotPublished"},
                    "recorded_at": "2027-01-10T00:00:00+00:00",
                }
            ],
        )
        audit_known = po.call("GET", f"{PO_BASE}/auditRecord?entityId=po-rejected-9")
        assert audit_known.status == 200
        assert len(audit_known.body) == 1
        # Unknown: 404 with a TMF Error body.
        unknown = po.call("GET", f"{PO_BASE}/auditRecord?entityId=po-9999-item-9")
        assert unknown.status == 404
        assert unknown.body["reason"] == "NotFound"


# ---------------------------------------------------------------------------
# PM scoping end-to-end (I-1) — assigned 200, unassigned 403, row-filter
# ---------------------------------------------------------------------------


class _AssignmentAwarePolicy:
    """A local stand-in for the delivered Cedar policy set (the service-suite
    ``FakePolicyClient`` pattern): a PM may read a ``ProjectRecord`` only for
    an assigned customer (``context.assignedCustomers`` vs the decision's
    ``targetCustomer``); admins and Client principals pass; collections pass
    (the handler row-filters). The contract harness's scripted fake answers a
    blanket ALLOW, so the unassigned-403 leg needs this evaluation — the
    real-Cedar verification of the deployed policy set is the security suite
    (``tests/security/test_project_management_security.py``)."""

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
    ) -> Any:
        from galaxy_common.policy import IsAuthorizedResult

        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
            }
        )
        kind = principal.get("entityType")
        roles: set[str] = set()
        if entities:
            attributes = entities[0].get("attributes") or {}
            roles = {
                str(entry.get("string"))
                for entry in (attributes.get("roles") or {}).get("set", [])
                if isinstance(entry, dict)
            }
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")
        if action_id == "readProjectData":
            if kind == "Client" or "admin" in roles:
                decision = "ALLOW"
            elif "customerProjectManager" not in roles:
                decision = "IMPLICIT_DENY"
            elif resource_type == "ProjectCollection":
                decision = "ALLOW"  # the handler row-filters the collection
            elif resource_type == "ProjectRecord":
                assigned = {
                    str(entry.get("string"))
                    for entry in (context.get("assignedCustomers") or {}).get("set", [])
                    if isinstance(entry, dict)
                }
                target = (context.get("targetCustomer") or {}).get("string")
                decision = "ALLOW" if target in assigned else "IMPLICIT_DENY"
            else:
                decision = "IMPLICIT_DENY"
        else:
            decision = "IMPLICIT_DENY"
        return IsAuthorizedResult(decision=decision)


def _pm_audit_rows(conn: Any) -> list[dict[str, Any]]:
    return [
        {
            "id": f"audit-site-a1-{i}",
            "entity_type": "projectSite",
            "entity_id": str(pm.SITE_A1_ID),
            "order_id": None,
            "action": "update",
            "actor_id": "pm-1",
            "actor_type": "human",
            "correlation_id": "corr-pm",
            "old_values": {"addressLine1": "1 Old St"},
            "new_values": {"addressLine1": "2 New St"},
            "context": {},
            "recorded_at": f"2027-01-1{i + 1}T00:00:00+00:00",
        }
        for i in range(2)
    ] + [
        {
            "id": "audit-site-b1",
            "entity_type": "projectSite",
            "entity_id": str(pm.SITE_B1_ID),
            "order_id": None,
            "action": "update",
            "actor_id": "pm-9",
            "actor_type": "human",
            "correlation_id": "corr-pm-b",
            "old_values": {"addressLine1": "B Old St"},
            "new_values": {"addressLine1": "B New St"},
            "context": {},
            "recorded_at": "2027-01-05T00:00:00+00:00",
        }
    ]


def test_pm_scoping_assigned_200_unassigned_403_zero_entries() -> None:
    """Spec "A PM reads their site's history" + "Another customer's history
    is not disclosed": the assigned caller reads their site's entries; the
    unassigned customer's site answers 403 with ZERO entry content."""
    pm.reset_harness()
    conn = pm.dsql()
    conn.seed("project_audit_record", _pm_audit_rows(conn))
    # Install the assignment-aware policy fake AFTER reset_harness (which
    # reinstalls the blanket-ALLOW scripted fake).
    from project_management import deps

    deps.set_vp_client(_AssignmentAwarePolicy())
    pm.set_caller(pm.PM_CALLER)  # assigned to c-1 (project A / site A1)
    try:
        with pm.caller_injection():
            assigned = pm.call("GET", f"{PM_BASE}/auditRecord?entityId={pm.SITE_A1_ID}")
        assert assigned.status == 200
        assert len(assigned.body) == 2
        assert assigned.headers["x-total-count"] == "2"
        with pm.caller_injection():
            unassigned = pm.call(
                "GET", f"{PM_BASE}/auditRecord?entityId={pm.SITE_B1_ID}"
            )
        assert unassigned.status == 403
        # V-2: zero entry content in the deny body.
        serialized = str(unassigned.body)
        assert "B Old St" not in serialized
        assert "B New St" not in serialized
        assert "pm-9" not in serialized
    finally:
        pm.reset_harness()


def test_pm_collection_read_is_row_filtered_to_assigned_projects() -> None:
    """The delivered ``_collection_row_filter`` pattern: a collection read
    without ``entityId`` never shows another customer's entities."""
    pm.reset_harness()
    conn = pm.dsql()
    conn.seed("project_audit_record", _pm_audit_rows(conn))
    pm.set_caller(pm.PM_CALLER)
    try:
        with pm.caller_injection():
            result = pm.call("GET", f"{PM_BASE}/auditRecord")
        assert result.status == 200
        entity_ids = {entry["entityId"] for entry in result.body}
        assert str(pm.SITE_A1_ID) in entity_ids
        assert str(pm.SITE_B1_ID) not in entity_ids
    finally:
        pm.reset_harness()
