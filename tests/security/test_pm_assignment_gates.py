"""Gate, lifecycle, audit and append-only-control tests
(add-pm-assignment-and-checklists, task 12.7; threat-model S18/S20/S21/TM-5;
design › Test design hooks › Append-only evidence; project-management spec:
closure gate, closed-project guard, customer acceptance, checklist templates).

Two harnesses:

* the real router/handlers over ``tests/contract/project_management_wsgi``
  (fake DSQL with real rollback semantics, moto idempotency table, scripted
  policy client) for the gate order, the closed-project guard on every
  mutation endpoint, acceptance immutability/scoping, template/rule audit
  (TM-5) and the closure invariant; and
* the local PostgreSQL cluster from ``tests/integration/test_pm_assignment_local``
  for the one concurrency proof: the handoff gate counts open mandatory items
  **inside its gate transaction**, so a completion that commits after the
  gate's snapshot is not half-applied (the gate refuses, readiness stays
  pending) and the next gate reflects the completion.

It also carries the **static source-scan test** for the code-level
append-only/immutability control (m-3470 / decision m-3540 — the table-level
DSQL grants were withdrawn, ICA-12 admin posture accepted residual): no
``UPDATE`` or ``DELETE`` SQL statement targets ``project_assignment_history``,
``project_task_action`` or ``project_customer_acceptance``; the only write to
``project_customer_acceptance`` is the single ``INSERT`` in
``domain/checklists.py``'s acceptance-capture path.

Run (from the repository root)::

    uv run pytest tests/security/test_pm_assignment_gates.py -q
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Self

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from project_management_wsgi import (
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    PM_CALLER,
    PM_SECOND_SUB,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    outbox_rows,
    reset_harness,
    set_caller,
    set_policy,
    table_rows,
)

BASE = "/tmf-api/projectManagement/v5"
NOW = "2026-12-06T18:00:00+00:00"

PM_C2_ONLY_SUB = "pm-c2-only"


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", IDEMPOTENCY_TABLE)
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
def _moto_idempotency_table() -> Iterator[None]:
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
def _isolate() -> Iterator[None]:
    reset_harness()
    _clear_idempotency_table()
    with caller_injection():
        yield


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _assert_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")
    if reason is not None:
        assert result.body["reason"] == reason


def _project_row(
    project_id: str,
    *,
    customer: str = "c-1",
    owner: str | None = "pm-contract-sub",
    state: str = "active",
    readiness: str = "pending",
) -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": "Gate project",
        "description": None,
        "state": state,
        "source": "manual",
        "created_at": NOW,
        "updated_at": NOW,
        "owner_user_id": owner,
        "execution_readiness": readiness,
    }


def _seed_project(project_id: str, **kwargs: Any) -> None:
    dsql().seed("project_customer_project", [_project_row(project_id, **kwargs)])


def _seed_checklist(
    checklist_id: str, project_id: str, kind: str, items: list[dict[str, Any]]
) -> None:
    dsql().seed(
        "project_checklist",
        [
            {
                "id": checklist_id,
                "customer_project_id": project_id,
                "kind": kind,
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )
    rows = []
    for index, item in enumerate(items):
        rows.append(
            {
                "id": item["id"],
                "project_checklist_id": checklist_id,
                "template_item_id": None,
                "item_key": item.get("item_key"),
                "label": item["label"],
                "mandatory": item.get("mandatory", True),
                "state": item.get("state", "open"),
                "assigned_to_user_id": None,
                "completed_by_user_id": item.get("completed_by_user_id"),
                "completed_at": item.get("completed_at"),
                "created_at": f"2026-12-06T18:00:0{index}+00:00",
            }
        )
    dsql().seed("project_checklist_item", rows)


def _state_events() -> list[dict[str, Any]]:
    return [
        row
        for row in outbox_rows()
        if row.get("event_type") == "CustomerProjectStateChangeEvent"
    ]


# ===========================================================================
# 1. Handoff readiness gate: counts inside the gate transaction (PG harness)
# ===========================================================================


def _pg_local() -> Any:
    if not all(shutil.which(b) for b in ("initdb", "pg_ctl")):
        pytest.skip(
            "local PostgreSQL (initdb/pg_ctl) not available for the gate concurrency leg"
        )
    sys.path.insert(0, str(ROOT / "tests" / "integration"))
    import test_pm_assignment_local as local

    return local


@pytest.fixture(scope="module")
def pg_cluster() -> Iterator[Any]:
    local = _pg_local()
    cluster = local.Cluster()
    try:
        yield cluster
    finally:
        cluster.stop()


def _pg_seed_project_with_open_item(cluster: Any, suffix: str) -> tuple[str, str]:
    project_id = f"d1d2d3e4-0000-4000-8000-0000000000{suffix}"
    checklist_id = f"d1d2d3e4-0000-4000-8000-0000000001{suffix}"
    item_id = f"d1d2d3e4-0000-4000-8000-0000000002{suffix}"
    cluster.execute(
        "INSERT INTO project_customer_project (id, customer_external_id, name, state, source, "
        "owner_user_id, execution_readiness) VALUES (%s, 'c-1', 'Gate race', 'active', 'manual', "
        "'pm-1', 'pending')",
        (project_id,),
    )
    cluster.execute(
        "INSERT INTO project_checklist (id, customer_project_id, kind) VALUES (%s, %s, 'handoff')",
        (checklist_id, project_id),
    )
    cluster.execute(
        "INSERT INTO project_checklist_item (id, project_checklist_id, label, mandatory, state) "
        "VALUES (%s, %s, 'Confirm site access', true, 'open')",
        (item_id, checklist_id),
    )
    return project_id, item_id


def test_readiness_gate_counts_inside_the_transaction_and_reflects_concurrent_completion(
    pg_cluster: Any,
) -> None:
    """The handoff gate counts open mandatory items inside the gate
    transaction: a completion committed BEFORE the gate's snapshot allows the
    transition; a completion committed AFTER the snapshot is not half-applied
    (the gate refuses with 409 ``OpenMandatoryChecklistItems`` and readiness
    stays pending), and a subsequent gate reflects the completion and turns
    the project ready."""
    local = _pg_local()
    from project_management import deps as pm_deps
    from project_management.domain import checklists as checklists_domain

    pg_cluster.reset()
    provider = local.PgProvider(pg_cluster)
    pm_deps.set_provider(provider)

    # Case A — completion before the gate transaction's snapshot → ready.
    before_pid, before_item = _pg_seed_project_with_open_item(pg_cluster, "01")
    checklists_domain.complete_checklist_item(
        provider, item_id=before_item, actor="pm-1"
    )
    ready = checklists_domain.mark_ready_for_execution(provider, project_id=before_pid)
    assert ready["execution_readiness"] == "ready"
    row = pg_cluster.query(
        "SELECT execution_readiness FROM project_customer_project WHERE id = %s",
        (before_pid,),
    )
    assert row[0][0] == "ready"

    # Case B — completion commits after the gate transaction's snapshot.
    during_pid, during_item = _pg_seed_project_with_open_item(pg_cluster, "02")
    hooks = local.hooks
    import threading

    class Pause:
        def __init__(self, fragment: str) -> None:
            self.fragment = fragment
            self.reached = threading.Event()
            self.release_event = threading.Event()
            hooks.append(self)

        def __call__(self, thread_name: str, sql: str) -> None:
            if self.fragment in sql and not self.reached.is_set():
                self.reached.set()
                self.release_event.wait(20)

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            hooks.remove(self)

    results: dict[str, Any] = {}
    with Pause("FROM project_checklist_item WHERE project_checklist_id") as pause:

        def gate_worker() -> None:
            try:
                checklists_domain.mark_ready_for_execution(
                    provider, project_id=during_pid
                )
            except BaseException as exc:  # noqa: BLE001 — captured
                results["gate"] = exc

        thread = threading.Thread(target=gate_worker, name="gate")
        thread.start()
        assert pause.reached.wait(20), "the gate reached its open-items count"
        # Concurrent completion commits while the gate is paused inside its txn.
        checklists_domain.complete_checklist_item(
            provider, item_id=during_item, actor="pm-1"
        )
        pause.release_event.set()
        thread.join(30)

    from galaxy_common.tmf import TmfApiError

    gate_exc = results.get("gate")
    assert isinstance(gate_exc, TmfApiError), results
    assert gate_exc.reason == "OpenMandatoryChecklistItems"
    # The concurrent completion was not half-applied: readiness stays pending.
    row = pg_cluster.query(
        "SELECT execution_readiness FROM project_customer_project WHERE id = %s",
        (during_pid,),
    )
    assert row[0][0] == "pending"
    item_state = pg_cluster.query(
        "SELECT state FROM project_checklist_item WHERE id = %s", (during_item,)
    )
    assert item_state[0][0] == "complete"

    # A subsequent gate reflects the committed completion → ready.
    retried = checklists_domain.mark_ready_for_execution(
        provider, project_id=during_pid
    )
    assert retried["execution_readiness"] == "ready"


# ===========================================================================
# 2. Readiness gate shapes (fake harness): refusal names items, no event
# ===========================================================================


def test_readiness_refused_names_open_items_no_event_and_succeeds_after_completion() -> (
    None
):
    """Spec: 'Readiness is refused while mandatory items are open' /
    'Readiness succeeds once all mandatory items are complete' — 409
    ``OpenMandatoryChecklistItems`` with ``openItems[]``; readiness unchanged
    and no event; after completion 200 ready (optional open items never
    block)."""
    _seed_project("c1c2d3e4-0000-4000-8000-000000000001")
    _seed_checklist(
        "c1c2d3e4-0000-4000-8000-000000000011",
        "c1c2d3e4-0000-4000-8000-000000000001",
        "handoff",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000021",
                "label": "Confirm site access",
                "mandatory": True,
            },
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000022",
                "label": "Kickoff notes",
                "mandatory": False,
            },
        ],
    )
    gate = call(
        "POST",
        f"{BASE}/customerProject/c1c2d3e4-0000-4000-8000-000000000001/readyForExecution",
        headers=_idem("key-gate-refuse"),
    )
    _assert_error(gate, 409, "OpenMandatoryChecklistItems")
    assert gate.body["openItems"] == [
        {
            "id": "c1c2d3e4-0000-4000-8000-000000000021",
            "label": "Confirm site access",
            "mandatory": True,
        }
    ]
    assert outbox_rows() == []
    assert (
        call(
            "GET", f"{BASE}/customerProject/c1c2d3e4-0000-4000-8000-000000000001"
        ).body["executionReadiness"]
        == "pending"
    )

    completed = call(
        "POST",
        f"{BASE}/projectChecklistItem/c1c2d3e4-0000-4000-8000-000000000021/complete",
        headers=_idem("key-gate-complete"),
    )
    assert completed.status == 200, completed.body
    assert completed.body["state"] == "complete"
    assert completed.body["completedByUserId"] == ADMIN_CALLER.subject
    assert completed.body.get("completedAt")

    # The optional item stays open — it never blocks readiness.
    ready = call(
        "POST",
        f"{BASE}/customerProject/c1c2d3e4-0000-4000-8000-000000000001/readyForExecution",
        headers=_idem("key-gate-ready"),
    )
    assert ready.status == 200, ready.body
    assert ready.body["executionReadiness"] == "ready"

    # Re-running after ready is an idempotent 200 with no additional event.
    events_before = len(outbox_rows())
    again = call(
        "POST",
        f"{BASE}/customerProject/c1c2d3e4-0000-4000-8000-000000000001/readyForExecution",
        headers=_idem("key-gate-ready-2"),
    )
    assert again.status == 200
    assert again.body["executionReadiness"] == "ready"
    assert len(outbox_rows()) == events_before


# ===========================================================================
# 3. Closure gate order (pinned) and closure success
# ===========================================================================

ORDER_PROJECT = "c1c2d3e4-0000-4000-8000-000000000101"
NO_CLOSURE_PROJECT = "c1c2d3e4-0000-4000-8000-000000000102"
OPEN_ITEMS_PROJECT = "c1c2d3e4-0000-4000-8000-000000000103"
NO_ACCEPTANCE_PROJECT = "c1c2d3e4-0000-4000-8000-000000000104"
SUCCESS_PROJECT = "c1c2d3e4-0000-4000-8000-000000000105"


def test_closure_refusal_order_no_closure_then_open_items_then_missing_acceptance() -> (
    None
):
    """Spec: 'Closing a project with no closure checklist is refused' /
    'Closure is refused while mandatory items are open' / 'Closure is refused
    when no customer acceptance record exists' — the pinned order: (1) no
    closure checklist → ``NoClosureChecklist``; (2) open mandatory items →
    ``OpenMandatoryClosureItems`` naming each; (3) complete items and no
    captured acceptance → ``MissingCustomerAcceptance``. Every refusal leaves
    the project active and publishes no state event."""

    def close(project_id: str, key: str) -> Any:
        return call(
            "PATCH",
            f"{BASE}/customerProject/{project_id}",
            headers=_idem(key),
            json_body={"state": "closed"},
            content_type="application/merge-patch+json",
        )

    # (1) No closure checklist: refused even though no acceptance exists too.
    _seed_project(NO_CLOSURE_PROJECT)
    first = close(NO_CLOSURE_PROJECT, "key-close-no-checklist")
    _assert_error(first, 409, "NoClosureChecklist")
    assert first.body["message"]
    assert (
        call("GET", f"{BASE}/customerProject/{NO_CLOSURE_PROJECT}").body["state"]
        == "active"
    )
    assert _state_events() == []

    # (2) Open mandatory closure items: refused, openItems[] names each item.
    _seed_project(OPEN_ITEMS_PROJECT)
    _seed_checklist(
        "c1c2d3e4-0000-4000-8000-000000000131",
        OPEN_ITEMS_PROJECT,
        "closure",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000141",
                "label": "Supplier invoice clearance",
                "mandatory": True,
            },
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000142",
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            },
        ],
    )
    second = close(OPEN_ITEMS_PROJECT, "key-close-open-items")
    _assert_error(second, 409, "OpenMandatoryClosureItems")
    assert {item["id"] for item in second.body["openItems"]} == {
        "c1c2d3e4-0000-4000-8000-000000000141",
        "c1c2d3e4-0000-4000-8000-000000000142",
    }
    assert "Supplier invoice clearance" in second.body["message"]
    assert (
        call("GET", f"{BASE}/customerProject/{OPEN_ITEMS_PROJECT}").body["state"]
        == "active"
    )
    assert _state_events() == []

    # (3) All closure items complete but no captured acceptance record → refused
    # naming the missing customer acceptance (legacy/direct-seed state; the API
    # creation invariant prevents this via a template without the acceptance
    # item, but the gate itself must refuse it).
    _seed_project(NO_ACCEPTANCE_PROJECT)
    _seed_checklist(
        "c1c2d3e4-0000-4000-8000-000000000132",
        NO_ACCEPTANCE_PROJECT,
        "closure",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000143",
                "label": "Supplier invoice clearance",
                "mandatory": True,
                "state": "complete",
                "completed_by_user_id": "pm-contract-sub",
                "completed_at": NOW,
            }
        ],
    )
    third = close(NO_ACCEPTANCE_PROJECT, "key-close-missing-acceptance")
    _assert_error(third, 409, "MissingCustomerAcceptance")
    assert "customer acceptance" in third.body["message"].lower()
    assert (
        call("GET", f"{BASE}/customerProject/{NO_ACCEPTANCE_PROJECT}").body["state"]
        == "active"
    )
    assert _state_events() == []


def test_closure_succeeds_only_with_items_complete_and_acceptance_captured() -> None:
    """Spec: 'Closure succeeds when the checklist is complete and acceptance is
    captured' — completing the mandatory customer-acceptance item captures the
    immutable acceptance in the same transaction; closing then succeeds (200,
    state closed) and publishes exactly one
    ``CustomerProjectStateChangeEvent``; acceptance stays retrievable."""
    _seed_project(SUCCESS_PROJECT)
    _seed_checklist(
        "c1c2d3e4-0000-4000-8000-000000000133",
        SUCCESS_PROJECT,
        "closure",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000144",
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            }
        ],
    )
    captured = call(
        "POST",
        f"{BASE}/projectChecklistItem/c1c2d3e4-0000-4000-8000-000000000144/complete",
        headers=_idem("key-acceptance-capture"),
        json_body={"evidenceReference": "ev-1"},
    )
    assert captured.status == 200, captured.body
    acceptances = call(
        "GET", f"{BASE}/projectAcceptance?customerProjectId={SUCCESS_PROJECT}"
    )
    assert acceptances.status == 200
    assert len(acceptances.body) == 1
    acceptance = acceptances.body[0]
    assert acceptance["acceptedByUserId"] == ADMIN_CALLER.subject
    assert acceptance["evidenceReference"] == "ev-1"

    closed = call(
        "PATCH",
        f"{BASE}/customerProject/{SUCCESS_PROJECT}",
        headers=_idem("key-close-success"),
        json_body={"state": "closed"},
        content_type="application/merge-patch+json",
    )
    assert closed.status == 200, closed.body
    assert closed.body["state"] == "closed"
    assert len(_state_events()) == 1
    assert (
        _state_events()[0]["payload"]["data"]["event"]["customerProject"]["state"]
        == "closed"
    )

    fetched = call("GET", f"{BASE}/projectAcceptance/{acceptance['id']}")
    assert fetched.status == 200
    assert fetched.body == acceptance


# ===========================================================================
# 4. Closed-project guard on EVERY mutation endpoint (409 after Cedar)
# ===========================================================================

CLOSED_PROJECT = "c1c2d3e4-0000-4000-8000-000000000201"
CLOSED_TASK = "c1c2d3e4-0000-4000-8000-000000000211"
CLOSED_RAITEM = "c1c2d3e4-0000-4000-8000-000000000212"
CLOSED_CHECKLIST = "c1c2d3e4-0000-4000-8000-000000000213"
CLOSED_ITEM = "c1c2d3e4-0000-4000-8000-000000000214"


def _seed_closed_project() -> None:
    _seed_project(CLOSED_PROJECT, state="closed", readiness="ready")
    dsql().seed(
        "project_task",
        [
            {
                "id": CLOSED_TASK,
                "customer_project_id": CLOSED_PROJECT,
                "site_id": None,
                "title": "Closed task",
                "description": None,
                "owner": "pm-contract-sub",
                "status": "open",
                "due_date": None,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )
    dsql().seed(
        "project_ra_item",
        [
            {
                "id": CLOSED_RAITEM,
                "customer_project_id": CLOSED_PROJECT,
                "site_id": None,
                "ra_type": "risk",
                "title": "Closed risk",
                "description": None,
                "owner": "pm-contract-sub",
                "status": "open",
                "due_date": None,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )
    _seed_checklist(
        CLOSED_CHECKLIST,
        CLOSED_PROJECT,
        "closure",
        [{"id": CLOSED_ITEM, "label": "Closed item", "mandatory": True}],
    )


@pytest.mark.parametrize(
    "method,path,body,content_type",
    [
        (
            "PATCH",
            f"{BASE}/customerProject/{CLOSED_PROJECT}",
            {"name": "Hijack"},
            "application/merge-patch+json",
        ),
        (
            "POST",
            f"{BASE}/projectTask",
            {"customerProjectId": CLOSED_PROJECT, "title": "New task"},
            "application/json",
        ),
        (
            "PATCH",
            f"{BASE}/projectTask/{CLOSED_TASK}",
            {"title": "Changed"},
            "application/merge-patch+json",
        ),
        (
            "POST",
            f"{BASE}/raItem",
            {
                "customerProjectId": CLOSED_PROJECT,
                "raType": "risk",
                "title": "New risk",
                "owner": "pm-contract-sub",
            },
            "application/json",
        ),
        (
            "PATCH",
            f"{BASE}/raItem/{CLOSED_RAITEM}",
            {"title": "Changed"},
            "application/merge-patch+json",
        ),
        (
            "POST",
            f"{BASE}/customerProject/{CLOSED_PROJECT}/claim",
            None,
            "application/json",
        ),
        (
            "POST",
            f"{BASE}/customerProject/{CLOSED_PROJECT}/assign",
            {"targetOwner": PM_SECOND_SUB},
            "application/json",
        ),
        (
            "POST",
            f"{BASE}/customerProject/{CLOSED_PROJECT}/transfer",
            {"targetOwner": PM_SECOND_SUB},
            "application/json",
        ),
        (
            "POST",
            f"{BASE}/customerProject/{CLOSED_PROJECT}/readyForExecution",
            None,
            "application/json",
        ),
        ("POST", f"{BASE}/projectTask/{CLOSED_TASK}/recall", None, "application/json"),
        (
            "POST",
            f"{BASE}/projectTask/{CLOSED_TASK}/bypass",
            {"reason": "no"},
            "application/json",
        ),
        (
            "POST",
            f"{BASE}/projectTask/{CLOSED_TASK}/transfer",
            {"targetOwner": "pm-second"},
            "application/json",
        ),
        (
            "POST",
            f"{BASE}/projectChecklistItem/{CLOSED_ITEM}/complete",
            None,
            "application/json",
        ),
    ],
)
def test_closed_project_rejects_every_mutation_with_409_project_closed(
    method: str, path: str, body: Any, content_type: str
) -> None:
    """Spec: 'Closed project rejects mutations' — every mutation endpoint
    answers 409 ``ProjectClosed`` after authorization; nothing changes and no
    event/history/action row is written."""
    _seed_closed_project()
    set_caller(ADMIN_CALLER)
    result = call(
        method,
        path,
        headers=_idem(f"key-closed-{path.rsplit('/', 1)[-1]}-{method}"),
        json_body=body,
        content_type=content_type,
    )
    _assert_error(result, 409, "ProjectClosed")
    assert (
        call("GET", f"{BASE}/customerProject/{CLOSED_PROJECT}").body["state"]
        == "closed"
    )
    assert table_rows("project_assignment_history") == []
    assert table_rows("project_task_action") == []
    assert outbox_rows() == []
    assert (
        call("GET", f"{BASE}/projectChecklistItem/{CLOSED_ITEM}").body["state"]
        == "open"
    )


def test_closed_project_guard_runs_after_cedar_unauthorized_caller_gets_403() -> None:
    """Spec: 'Closed project rejects mutations' after authorization — an
    unauthorized caller gets the ordinary 403 (never the named closed state,
    no oracle)."""
    _seed_closed_project()
    set_policy(decision="EXPLICIT_DENY")
    denied = call(
        "POST",
        f"{BASE}/customerProject/{CLOSED_PROJECT}/transfer",
        headers=_idem("key-closed-denied"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(denied, 403, "Forbidden")
    assert "closed" not in str(denied.body).lower()


# ===========================================================================
# 5. Acceptance immutability + scoping
# ===========================================================================


def test_acceptance_cannot_be_altered_or_deleted_and_second_capture_is_409() -> None:
    """Spec: 'Acceptance record cannot be altered' / 'Acceptance cannot be
    captured twice' — PATCH/DELETE always 409 ``ImmutableRecord``; a second
    capture with a different Idempotency-Key is 409 ``ImmutableRecord`` and
    exactly one acceptance row remains unchanged."""
    project = "c1c2d3e4-0000-4000-8000-000000000301"
    _seed_project(project)
    _seed_checklist(
        "c1c2d3e4-0000-4000-8000-000000000331",
        project,
        "closure",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000341",
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            }
        ],
    )
    first = call(
        "POST",
        f"{BASE}/projectChecklistItem/c1c2d3e4-0000-4000-8000-000000000341/complete",
        headers=_idem("key-accept-first"),
        json_body={"evidenceReference": "ev-1"},
    )
    assert first.status == 200, first.body
    rows = table_rows("project_customer_acceptance")
    assert len(rows) == 1
    acceptance_id = rows[0]["id"]

    second = call(
        "POST",
        f"{BASE}/projectChecklistItem/c1c2d3e4-0000-4000-8000-000000000341/complete",
        headers=_idem("key-accept-second"),
        json_body={"evidenceReference": "ev-2"},
    )
    _assert_error(second, 409, "ImmutableRecord")
    assert table_rows("project_customer_acceptance") == rows

    patch = call(
        "PATCH",
        f"{BASE}/projectAcceptance/{acceptance_id}",
        headers=_idem("key-accept-patch"),
        json_body={"evidenceReference": "ev-3"},
        content_type="application/merge-patch+json",
    )
    _assert_error(patch, 409, "ImmutableRecord")
    delete = call(
        "DELETE",
        f"{BASE}/projectAcceptance/{acceptance_id}",
        headers=_idem("key-accept-delete"),
    )
    _assert_error(delete, 409, "ImmutableRecord")
    assert table_rows("project_customer_acceptance") == rows


def test_acceptance_read_is_403_for_a_non_covering_caller_and_200_for_covering() -> (
    None
):
    """Spec: 'Acceptance of an unassigned customer's project is refused' — a
    caller not covering the project's customer is refused 403 with no data;
    a covering caller reads 200 (the acceptance stays retrievable after
    closure)."""
    project = "c1c2d3e4-0000-4000-8000-000000000302"
    _seed_project(project, state="closed", readiness="ready")
    dsql().seed(
        "project_customer_acceptance",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000352",
                "customer_project_id": project,
                "accepted_by_user_id": "pm-contract-sub",
                "accepted_at": NOW,
                "evidence_reference": "ev-1",
            }
        ],
    )
    set_caller(PM_CALLER)  # covers c-1 (the project's customer)
    allowed = call(
        "GET", f"{BASE}/projectAcceptance/c1c2d3e4-0000-4000-8000-000000000352"
    )
    assert allowed.status == 200, allowed.body
    assert allowed.body["evidenceReference"] == "ev-1"

    # The coverage decision is the Cedar readProjectData check: script the
    # explicit deny for the non-covering caller (the real-Cedar matrix is the
    # policy suite) and assert no record is disclosed.
    set_policy(decision="EXPLICIT_DENY")
    denied = call(
        "GET", f"{BASE}/projectAcceptance/c1c2d3e4-0000-4000-8000-000000000352"
    )
    _assert_error(denied, 403, "Forbidden")
    assert "ev-1" not in str(denied.body)
    assert table_rows("project_customer_acceptance")[0]["evidence_reference"] == "ev-1"


# ===========================================================================
# 6. Template invariant, default selection and config-CRUD audit (TM-5)
# ===========================================================================


def test_closure_template_invariant_rejection_writes_nothing_and_no_audit_row() -> None:
    """Spec: 'Closure template without a mandatory customer-acceptance item is
    rejected' — 400 ``ClosureAcceptanceItemRequired`` on create and update;
    nothing changed and no audit row/event."""
    bad = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-bad"),
        json_body={
            "kind": "closure",
            "name": "No acceptance",
            "items": [{"label": "Invoice clearance", "mandatory": True}],
        },
    )
    _assert_error(bad, 400, "ClosureAcceptanceItemRequired")
    assert table_rows("project_checklist_template") == []
    assert table_rows("identity_audit_entry") == []
    assert outbox_rows() == []

    # A good closure template is 201 and audited; a directly-seeded legacy
    # closure template lacking the item cannot be updated (re-validated).
    good = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-good"),
        json_body={
            "kind": "closure",
            "name": "Closure",
            "items": [
                {
                    "label": "Customer acceptance",
                    "mandatory": True,
                    "itemKey": "customerAcceptance",
                }
            ],
        },
    )
    assert good.status == 201, good.body
    dsql().seed(
        "project_checklist_template",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000401",
                "kind": "closure",
                "name": "Legacy closure",
                "priority": 0,
                "active": True,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )
    dsql().seed(
        "project_checklist_template_item",
        [
            {
                "id": "c1c2d3e4-0000-4000-8000-000000000411",
                "template_id": "c1c2d3e4-0000-4000-8000-000000000401",
                "label": "Invoice clearance",
                "mandatory": True,
                "item_key": None,
                "default_owner_user_id": None,
                "document_type_binding": None,
                "position": 0,
            }
        ],
    )
    audit_before = len(table_rows("identity_audit_entry"))
    refused_update = call(
        "PATCH",
        f"{BASE}/projectChecklistTemplate/c1c2d3e4-0000-4000-8000-000000000401",
        headers=_idem("key-gate-tpl-legacy"),
        json_body={"name": "Changed"},
        content_type="application/merge-patch+json",
    )
    _assert_error(refused_update, 400, "ClosureAcceptanceItemRequired")
    assert len(table_rows("identity_audit_entry")) == audit_before
    assert table_rows("project_checklist_template")[-1]["name"] == "Legacy closure"


def test_template_default_is_lowest_priority_active_and_wrong_kind_is_404() -> None:
    """Spec: 'Lowest-priority active template is the default' / 'Unknown named
    template is rejected' — the created project's checklist copies the
    lowest-priority active template; an explicit template of the wrong kind or
    an unknown id is 404 with no project created; deleting an instantiated
    template is 409 ``TemplateInUse``."""
    high = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-high"),
        json_body={
            "kind": "handoff",
            "name": "High priority",
            "priority": 5,
            "items": [{"label": "High item", "mandatory": True}],
        },
    )
    low = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-low"),
        json_body={
            "kind": "handoff",
            "name": "Low priority",
            "priority": 1,
            "items": [{"label": "Low item", "mandatory": True}],
        },
    )
    closure = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-closure"),
        json_body={
            "kind": "closure",
            "name": "Closure",
            "items": [
                {
                    "label": "Customer acceptance",
                    "mandatory": True,
                    "itemKey": "customerAcceptance",
                }
            ],
        },
    )
    assert high.status == 201 and low.status == 201 and closure.status == 201
    high_id, low_id, closure_id = high.body["id"], low.body["id"], closure.body["id"]

    created = call(
        "POST",
        f"{BASE}/customerProject",
        headers=_idem("key-gate-project-default"),
        json_body={"customerExternalId": "c-1", "name": "Default selector"},
    )
    assert created.status == 201, created.body
    project_id = created.body["id"]
    checklists = call("GET", f"{BASE}/projectChecklist?customerProjectId={project_id}")
    handoff = next(row for row in checklists.body if row["kind"] == "handoff")
    assert handoff["templateId"] == low_id, (
        "lowest-priority active template is the default"
    )
    assert high_id != handoff["templateId"]

    # Wrong-kind explicit template → 404 and no project created.
    count_before = len(table_rows("project_customer_project"))
    wrong_kind = call(
        "POST",
        f"{BASE}/customerProject",
        headers=_idem("key-gate-project-wrong-kind"),
        json_body={
            "customerExternalId": "c-1",
            "name": "Wrong kind",
            "handoffTemplateId": closure_id,
        },
    )
    _assert_error(wrong_kind, 404)
    assert len(table_rows("project_customer_project")) == count_before

    # The instantiated template cannot be deleted (409 TemplateInUse); the
    # uninstantiated higher-priority template can (204).
    used_delete = call(
        "DELETE",
        f"{BASE}/projectChecklistTemplate/{low_id}",
        headers=_idem("key-gate-del-used"),
    )
    _assert_error(used_delete, 409, "TemplateInUse")
    assert call("GET", f"{BASE}/projectChecklistTemplate/{low_id}").status == 200
    unused_delete = call(
        "DELETE",
        f"{BASE}/projectChecklistTemplate/{high_id}",
        headers=_idem("key-gate-del-unused"),
    )
    assert unused_delete.status == 204


def test_config_crud_writes_one_audit_row_per_mutation_and_none_on_rejection() -> None:
    """TM-5: every rule/template create/update/delete writes one
    ``identity_audit_entry`` row in the same transaction with the action,
    the target resource id and the verified actor; a rejected mutation writes
    none."""
    rule = call(
        "POST",
        f"{BASE}/projectAssignmentRule",
        headers=_idem("key-gate-rule-create"),
        json_body={
            "priority": 1,
            "customerExternalId": "c-1",
            "targetUserId": PM_SECOND_SUB,
        },
    )
    assert rule.status == 201, rule.body
    rule_id = rule.body["id"]

    # Rejected duplicate priority (the unique constraint) → 409, no audit row.
    dsql()._unique_violation_on = "INSERT INTO project_assignment_rule"
    duplicate = call(
        "POST",
        f"{BASE}/projectAssignmentRule",
        headers=_idem("key-gate-rule-dup"),
        json_body={
            "priority": 1,
            "customerExternalId": "c-2",
            "targetUserId": PM_SECOND_SUB,
        },
    )
    _assert_error(duplicate, 409)
    dsql()._unique_violation_on = None

    patched = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-gate-rule-patch"),
        json_body={"active": False},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    deleted = call(
        "DELETE",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-gate-rule-delete"),
    )
    assert deleted.status == 204

    template = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-gate-tpl-create"),
        json_body={"kind": "handoff", "name": "T", "items": [{"label": "Item"}]},
    )
    assert template.status == 201, template.body
    template_id = template.body["id"]
    renamed = call(
        "PATCH",
        f"{BASE}/projectChecklistTemplate/{template_id}",
        headers=_idem("key-gate-tpl-patch"),
        json_body={"name": "Renamed"},
        content_type="application/merge-patch+json",
    )
    assert renamed.status == 200, renamed.body
    template_deleted = call(
        "DELETE",
        f"{BASE}/projectChecklistTemplate/{template_id}",
        headers=_idem("key-gate-tpl-delete"),
    )
    assert template_deleted.status == 204

    audits = [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action")
        in (
            "rule.create",
            "rule.update",
            "rule.delete",
            "template.create",
            "template.update",
            "template.delete",
        )
    ]
    assert [row["action"] for row in audits] == [
        "rule.create",
        "rule.update",
        "rule.delete",
        "template.create",
        "template.update",
        "template.delete",
    ]
    assert [row["target"] for row in audits] == [
        rule_id,
        rule_id,
        rule_id,
        template_id,
        template_id,
        template_id,
    ]
    assert all(row["actor"] == ADMIN_CALLER.subject for row in audits)


# ===========================================================================
# 7. Static source scan — the code-level append-only control (m-3470)
# ===========================================================================

APPEND_ONLY_TABLES = (
    "project_assignment_history",
    "project_task_action",
    "project_customer_acceptance",
)
PM_SOURCE = ROOT / "services" / "project-management" / "src" / "project_management"


def _sql_literals_in(path: Path) -> list[str]:
    """The SQL-looking string constants in one Python source file."""
    tree = ast.parse(path.read_text())
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip()
            if re.match(
                r"^(INSERT\s+INTO|UPDATE\s+|DELETE\s+FROM|SELECT\s+|WITH\s+)",
                text,
                re.IGNORECASE,
            ):
                literals.append(text)
    return literals


def test_static_source_scan_no_update_or_delete_on_append_only_tables_and_single_acceptance_insert() -> (
    None
):
    """m-3470 / decision m-3540 — the code-level append-only/immutability
    control replacing the withdrawn table-level DSQL grants: scan every
    project-management source file and assert no ``UPDATE`` or ``DELETE`` SQL
    statement targets ``project_assignment_history``, ``project_task_action``
    or ``project_customer_acceptance``; the only write to
    ``project_customer_acceptance`` is the single INSERT in
    ``domain/checklists.py``'s acceptance-capture path."""
    all_sql: list[tuple[Path, str]] = []
    for path in sorted(PM_SOURCE.rglob("*.py")):
        for literal in _sql_literals_in(path):
            all_sql.append((path, literal))

    for table in APPEND_ONLY_TABLES:
        for path, literal in all_sql:
            assert not re.search(rf"\bUPDATE\s+{table}\b", literal, re.IGNORECASE), (
                f"UPDATE on append-only table {table} in {path.relative_to(ROOT)}"
            )
            assert not re.search(
                rf"\bDELETE\s+FROM\s+{table}\b", literal, re.IGNORECASE
            ), f"DELETE on append-only table {table} in {path.relative_to(ROOT)}"

    acceptance_inserts = [
        (path, literal)
        for path, literal in all_sql
        if re.search(
            r"\bINSERT\s+INTO\s+project_customer_acceptance\b", literal, re.IGNORECASE
        )
    ]
    assert len(acceptance_inserts) == 1, (
        f"expected exactly one INSERT path for project_customer_acceptance, got: "
        f"{[(str(p.relative_to(ROOT)), l[:60]) for p, l in acceptance_inserts]}"
    )
    insert_path, insert_literal = acceptance_inserts[0]
    assert insert_path == PM_SOURCE / "domain" / "checklists.py"
    assert "VALUES" in insert_literal.upper()

    # Every other SQL touching the acceptance table is a read (SELECT).
    for path, literal in all_sql:
        if "project_customer_acceptance" not in literal:
            continue
        if literal is insert_literal:
            continue
        assert re.match(r"^(SELECT|WITH)\b", literal, re.IGNORECASE), (
            f"unexpected non-read statement on project_customer_acceptance in "
            f"{path.relative_to(ROOT)}: {literal[:80]}"
        )

    # The two append-only logs are written only through INSERT.
    for table in ("project_assignment_history", "project_task_action"):
        for path, literal in all_sql:
            if table not in literal:
                continue
            assert re.match(r"^INSERT\s+INTO\b", literal, re.IGNORECASE) or re.match(
                r"^(SELECT|WITH)\b", literal, re.IGNORECASE
            ), (
                f"unexpected statement on {table} in {path.relative_to(ROOT)}: {literal[:80]}"
            )
