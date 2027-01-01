"""Target-coverage + rule fail-safe integration tests (add-pm-assignment-and-
checklists, task 12.6; threat-model TM-2 / S6 / S7; project-management spec
requirements 'Rule-based automatic assignment applies at project creation',
'Assignment to an invalid target is rejected', 'Unassigned projects land in
the unassigned queue').

The real router/handlers run over ``tests/contract/project_management_wsgi``
(identity directory seeded in the fake DSQL, real
``galaxy_common.directory`` reads, moto idempotency table, fake policy client).
Every path is parameterized so that **no path assigns without a validated
covering target**:

* manual claim (caller coverage), assign and transfer (target coverage):
  uncovered / inactive / non-PM → 400 ``InvalidTarget`` with the owner
  unchanged, no history row and no event; directory outage → 503 fail closed;
* the rule path (evaluation-time skip): no match, deactivated target, target
  not covering, directory outage and an assignment conflict all leave the
  project unassigned and emit the ``assignment_rule_skipped`` metric with the
  matching ``reason`` dimension (the five pinned dimensions are asserted);
* the unassigned queue stays summary-only and lists owner-less projects only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first (service path, env, caller injection).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    NO_ROLE_CALLER,
    PM_CALLER,
    PROJ_A_ID,
    PROJ_B_ID,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    remove_group_member,
    reset_harness,
    seed_group_coverage,
    set_caller,
    table_rows,
)
from project_management import deps
from project_management.domain import assignment as assignment_domain

BASE = "/tmf-api/projectManagement/v5"

PM_C2_ONLY_SUB = "pm-c2-only"
DISABLED_PM_SUB = "pm-disabled"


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


def _assert_error(result: Any, status: int, reason: str) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")
    assert result.body["reason"] == reason


# --------------------------------------------------------------------------
# Directory seeds (the fake DSQL identity mirror)
# --------------------------------------------------------------------------


def _seed_extra_users() -> None:
    """A PM covering ONLY c-2 (a target outside a c-1 project's coverage), a
    deactivated PM covering c-1, and a non-PM active user."""
    conn = dsql()
    conn.seed(
        "identity_user",
        [
            {"user_id": PM_C2_ONLY_SUB, "status": "active"},
            {"user_id": DISABLED_PM_SUB, "status": "disabled"},
        ],
    )
    conn.seed(
        "identity_user_role",
        [
            {"user_id": PM_C2_ONLY_SUB, "role_id": "role-pm"},
            {"user_id": DISABLED_PM_SUB, "role_id": "role-pm"},
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": PM_C2_ONLY_SUB, "customer_key": "c-2"},
            {"user_id": DISABLED_PM_SUB, "customer_key": "c-1"},
        ],
    )


def _seed_rule(
    priority: int = 1, customer: str = "c-1", target: str = "pm-c2-only"
) -> None:
    dsql().seed(
        "project_assignment_rule",
        [
            {
                "id": f"r0000000-0000-4000-8000-00000000000{priority}",
                "priority": priority,
                "customer_external_id": customer,
                "target_user_id": target,
                "active": True,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-06-06T18:00:00+00:00",
            }
        ],
    )


def _seed_project(
    project_id: str, customer: str = "c-1", owner: str | None = None
) -> None:
    dsql().seed(
        "project_customer_project",
        [
            {
                "id": project_id,
                "customer_external_id": customer,
                "name": "Coverage project",
                "description": None,
                "state": "active",
                "source": "orderFeed",
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
                "owner_user_id": owner,
                "execution_readiness": "pending",
            }
        ],
    )


def _history_rows() -> list[dict[str, Any]]:
    return table_rows("project_assignment_history")


class MetricRecorder:
    """Records the domain module's CloudWatch metric calls."""

    def __init__(self) -> None:
        self.dimensions: list[tuple[str, Any]] = []
        self.metrics: list[tuple[str, str, Any, dict[str, Any]]] = []

    def add_dimension(self, name: str, value: Any) -> None:
        self.dimensions.append((name, value))

    def add_metric(self, name: str, unit: str, value: Any) -> None:
        self.metrics.append((name, unit, value, dict(self.dimensions)))

    def reasons(self) -> list[str]:
        return [
            str(dims["reason"])
            for (name, _unit, _value, dims) in self.metrics
            if name == "assignment_rule_skipped" and "reason" in dims
        ]


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> MetricRecorder:
    recorder = MetricRecorder()
    monkeypatch.setattr(assignment_domain, "_metrics", recorder)
    return recorder


def _create_project(
    customer: str = "c-1", name: str = "New project", key: str = "key-create"
) -> Any:
    return call(
        "POST",
        f"{BASE}/customerProject",
        headers=_idem(key),
        json_body={"customerExternalId": customer, "name": name},
    )


# ===========================================================================
# 1. Manual target coverage: claim / assign / transfer
# ===========================================================================


def test_claim_by_non_covering_pm_is_400_and_leaves_queue_unchanged() -> None:
    """Spec: 'Claim by a project manager who does not cover the project's
    customer is rejected' — pm-contract-sub covers c-1 only; PROJ_B is c-2:
    400 ``InvalidTarget``, owner still null, history empty, one queue entry
    unchanged and no assignment event."""
    set_caller(PM_CALLER)
    result = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_B_ID}/claim",
        headers=_idem("key-claim-cov"),
    )
    _assert_error(result, 400, "InvalidTarget")
    assert _history_rows() == []
    assert table_rows("project_outbox") == []
    owner = call("GET", f"{BASE}/customerProject/{PROJ_B_ID}").body["ownerUserId"]
    assert owner is None
    queue_ids = {entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body}
    assert str(PROJ_B_ID) in queue_ids


@pytest.mark.parametrize(
    "target,label",
    [
        (PM_C2_ONLY_SUB, "uncovered customer"),
        (DISABLED_PM_SUB, "deactivated PM"),
        (NO_ROLE_CALLER.subject, "active non-PM"),
    ],
)
def test_assign_and_transfer_validate_target_coverage_status_and_role(
    target: str, label: str
) -> None:
    """Spec: 'Assignment to an invalid target is rejected' and 'Assignment to a
    target outside the project's customer coverage is rejected' — assign and
    transfer answer 400 ``InvalidTarget`` with the owner unchanged and no
    history row or assignment event."""
    _seed_extra_users()
    # Assign to an unassigned c-1 project.
    assigned = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/assign",
        headers=_idem(f"key-assign-{label}"),
        json_body={"targetOwner": target},
    )
    _assert_error(assigned, 400, "InvalidTarget")
    assert _history_rows() == []

    # Transfer of an owned c-1 project: seed the owner, then transfer.
    _seed_project(
        "b1c2d3e4-0000-4000-8000-000000000009", "c-1", owner=PM_CALLER.subject
    )
    transferred = call(
        "POST",
        f"{BASE}/customerProject/b1c2d3e4-0000-4000-8000-000000000009/transfer",
        headers=_idem(f"key-transfer-{label}"),
        json_body={"targetOwner": target},
    )
    _assert_error(transferred, 400, "InvalidTarget")
    owner = call(
        "GET", f"{BASE}/customerProject/b1c2d3e4-0000-4000-8000-000000000009"
    ).body["ownerUserId"]
    assert owner == PM_CALLER.subject, "the owner is unchanged on InvalidTarget"
    assert _history_rows() == []
    assert table_rows("project_outbox") == []


def test_manual_assignment_fails_closed_503_when_directory_unreachable_no_owner_change() -> (
    None
):
    """Spec: 'Assignment fails closed when the identity directory is
    unreachable' — claim/assign/transfer answer 503 ``ServiceUnavailable``
    with the owner unchanged, no history row and no event (never assigns
    unvalidated)."""
    _seed_extra_users()
    # Match only the identity_user status read (directory._SELECT_USER_STATUS),
    # not the shared effective-coverage query over identity_user_group* (which
    # would fail earlier inside authorize as 503 PolicyServiceUnavailable).
    dsql()._fail_on = "FROM identity_user WHERE"
    for method_path, body in (
        (
            f"{BASE}/customerProject/{PROJ_A_ID}/assign",
            {"targetOwner": PM_CALLER.subject},
        ),
        (
            f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
            {"targetOwner": PM_CALLER.subject},
        ),
    ):
        set_caller(ADMIN_CALLER)
        result = call(
            "POST",
            method_path,
            headers=_idem(f"key-503-{method_path.rsplit('/', 1)[-1]}"),
            json_body=body,
        )
        _assert_error(result, 503, "ServiceUnavailable")
    # Claim as a PM also fails closed 503.
    set_caller(PM_CALLER)
    claim = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/claim",
        headers=_idem("key-503-claim"),
    )
    _assert_error(claim, 503, "ServiceUnavailable")

    assert _history_rows() == []
    assert table_rows("project_outbox") == []
    assert (
        call("GET", f"{BASE}/customerProject/{PROJ_A_ID}").body["ownerUserId"] is None
    )


# ===========================================================================
# 2. Rule fail-safe: all five assignment_rule_skipped dimensions
# ===========================================================================


def test_no_matching_rule_emits_noRuleMatch_and_leaves_project_unassigned(
    metrics: MetricRecorder,
) -> None:
    """Spec: 'No matching rule leaves the project unassigned' — creation
    succeeds, the project is in the queue, no history row and the skip metric
    carries reason ``noRuleMatch``."""
    created = _create_project("c-2", "No rule project", key="key-rule-nomatch")
    assert created.status == 201, created.body
    assert created.body["ownerUserId"] is None
    project_id = created.body["id"]
    queue_ids = {entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body}
    assert project_id in queue_ids
    assert _history_rows() == []
    assert metrics.reasons() == ["noRuleMatch"]


def test_rule_with_deactivated_target_emits_targetNotActivePm_and_leaves_unassigned(
    metrics: MetricRecorder,
) -> None:
    """Spec: 'Rule with an invalid target leaves the project unassigned' — a
    rule targeting a deactivated user leaves the project in the queue (no
    assignment recorded) and emits ``assignment_rule_skipped(targetNotActivePm)``."""
    _seed_extra_users()
    _seed_rule(priority=1, customer="c-1", target=DISABLED_PM_SUB)
    created = _create_project("c-1", "Deactivated target", key="key-rule-disabled")
    assert created.status == 201, created.body
    assert created.body["ownerUserId"] is None
    project_id = created.body["id"]
    assert project_id in {
        entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body
    }
    assert _history_rows() == []
    assert metrics.reasons() == ["targetNotActivePm"]


def test_rule_target_not_covering_emits_targetNotCovering_and_leaves_unassigned(
    metrics: MetricRecorder,
) -> None:
    """Spec: 'Rule target not covering the project's customer leaves the
    project unassigned' — the target is an active PM covering c-2 only: the
    project stays in the queue and the skip metric carries
    ``targetNotCovering``."""
    _seed_extra_users()
    _seed_rule(priority=1, customer="c-1", target=PM_C2_ONLY_SUB)
    created = _create_project("c-1", "Uncovered rule target", key="key-rule-uncovered")
    assert created.status == 201, created.body
    assert created.body["ownerUserId"] is None
    assert str(created.body["id"]) in {
        entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body
    }
    assert _history_rows() == []
    assert metrics.reasons() == ["targetNotCovering"]


def test_rule_directory_outage_fails_safe_emits_targetLookupFailed(
    metrics: MetricRecorder,
) -> None:
    """The rule path fails SAFE to unassigned on a directory outage (never
    503, never blocks creation): creation succeeds, the project is in the
    queue, and the skip metric carries ``targetLookupFailed``."""
    _seed_rule(priority=1, customer="c-1", target=PM_CALLER.subject)
    # Boundary-specific fail injection: the identity_user status read only (the
    # shared coverage query over identity_user_group* must not fire here).
    dsql()._fail_on = "FROM identity_user WHERE"
    created = _create_project("c-1", "Directory outage", key="key-rule-outage")
    assert created.status == 201, created.body
    assert created.body["ownerUserId"] is None
    assert str(created.body["id"]) in {
        entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body
    }
    assert _history_rows() == []
    assert metrics.reasons() == ["targetLookupFailed"]


def test_rule_assignment_conflict_emits_assignmentConflict_and_never_overwrites(
    metrics: MetricRecorder,
) -> None:
    """The conditional assign (``WHERE owner_user_id IS NULL``) matches 0 rows
    when the project is already owned: the rule path fails safe, leaves the
    owner unchanged, writes no history row and emits
    ``assignment_rule_skipped(assignmentConflict)``."""
    _seed_rule(priority=1, customer="c-1", target=PM_CALLER.subject)
    already_owned_id = "b1c2d3e4-0000-4000-8000-000000000010"
    _seed_project(already_owned_id, "c-1", owner=NO_ROLE_CALLER.subject)
    assigned = assignment_domain.apply_assignment_rules(
        deps.get_provider(),
        project_id=already_owned_id,
        customer_external_id="c-1",
    )
    assert assigned is False
    assert metrics.reasons() == ["assignmentConflict"]
    assert _history_rows() == []
    assert (
        dsql().tables["project_customer_project"][-1]["owner_user_id"]
        == NO_ROLE_CALLER.subject
    )
    assert table_rows("project_outbox") == []


def test_rule_with_valid_covering_target_assigns_owner_removes_queue_and_records_rule_mode(
    metrics: MetricRecorder,
) -> None:
    """Spec: 'Matching rule assigns the owner at creation' — the project is
    created with the target as owner, never appears in the queue, records one
    ``rule`` history row and emits no skip metric."""
    _seed_rule(priority=1, customer="c-1", target=PM_CALLER.subject)
    created = _create_project("c-1", "Rule assigned", key="key-rule-match")
    assert created.status == 201, created.body
    assert created.body["ownerUserId"] == PM_CALLER.subject
    project_id = created.body["id"]
    assert project_id not in {
        entry["id"] for entry in call("GET", f"{BASE}/unassignedQueue").body
    }
    history = _history_rows()
    assert len(history) == 1
    assert history[0]["mode"] == "rule"
    assert history[0]["owner_user_id"] == PM_CALLER.subject
    assert history[0]["actor_user_id"] == "r0000000-0000-4000-8000-000000000001"
    assert metrics.reasons() == []


# ===========================================================================
# 3. The queue stays summary-only and lists only owner-less projects
# ===========================================================================


def test_group_coverage_grants_claim_and_assign_target_coverage() -> None:
    """Spec (identity-access): 'Group coverage satisfies the claim and
    assignment target check' — a PM who covers c-2 only through group
    membership claims a c-2 project; a group-covered PM is a valid assign
    target; removal revokes both on the next request and a group admin who is
    not a member is not a valid target."""
    # Claim: pm-contract-sub has no direct c-2 assignment; g-1 covers c-2.
    seed_group_coverage(
        "g-1",
        members=[PM_CALLER.subject],
        covered_customers=["c-2"],
    )
    set_caller(PM_CALLER)
    claimed = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_B_ID}/claim",
        headers=_idem("key-group-claim"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == PM_CALLER.subject
    assert len(_history_rows()) == 1
    assert _history_rows()[0]["mode"] == "claim"

    # Revocation: a second c-2 project cannot be claimed after removal.
    fresh_after_claim = "b1c2d3e4-0000-4000-8000-000000000021"
    _seed_project(fresh_after_claim, "c-2")
    remove_group_member("g-1", PM_CALLER.subject)
    revoked = call(
        "POST",
        f"{BASE}/customerProject/{fresh_after_claim}/claim",
        headers=_idem("key-group-claim-revoked"),
    )
    _assert_error(revoked, 400, "InvalidTarget")
    assert call("GET", f"{BASE}/customerProject/{fresh_after_claim}").body[
        "ownerUserId"
    ] is None

    # Assign target: a group-covered PM is a valid target for a c-2 project.
    group_target = "pm-group-target"
    admin_only = "pm-group-admin-only"
    dsql().seed(
        "identity_user",
        [
            {"user_id": group_target, "status": "active"},
            {"user_id": admin_only, "status": "active"},
        ],
    )
    dsql().seed(
        "identity_user_role",
        [
            {"user_id": group_target, "role_id": "role-pm"},
            {"user_id": admin_only, "role_id": "role-pm"},
        ],
    )
    seed_group_coverage("g-2", members=[group_target], covered_customers=["c-2"])
    # admin_only administers g-3 covering c-2 but is not a member — being a
    # group admin grants no coverage.
    seed_group_coverage("g-3", covered_customers=["c-2"])
    dsql().seed(
        "identity_user_group_admin",
        [
            {
                "id": "a0000000-0000-4000-8000-000000000011",
                "group_id": "g-3",
                "user_id": admin_only,
                "created_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )

    assign_project = "b1c2d3e4-0000-4000-8000-000000000022"
    _seed_project(assign_project, "c-2")
    assigned = call(
        "POST",
        f"{BASE}/customerProject/{assign_project}/assign",
        headers=_idem("key-group-assign"),
        json_body={"targetOwner": group_target},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == group_target

    # Group admin designation alone is not target coverage.
    admin_project = "b1c2d3e4-0000-4000-8000-000000000023"
    _seed_project(admin_project, "c-2")
    rejected = call(
        "POST",
        f"{BASE}/customerProject/{admin_project}/assign",
        headers=_idem("key-group-admin-assign"),
        json_body={"targetOwner": admin_only},
    )
    _assert_error(rejected, 400, "InvalidTarget")

    # Removal revokes target coverage on the next assignment.
    revoke_project = "b1c2d3e4-0000-4000-8000-000000000024"
    _seed_project(revoke_project, "c-2")
    remove_group_member("g-2", group_target)
    revoked_target = call(
        "POST",
        f"{BASE}/customerProject/{revoke_project}/assign",
        headers=_idem("key-group-assign-revoked"),
        json_body={"targetOwner": group_target},
    )
    _assert_error(revoked_target, 400, "InvalidTarget")


def test_queue_lists_only_ownerless_projects_and_carries_only_summary_fields() -> None:
    """Spec: 'Queue entries carry the project summary (id, name, description,
    customer reference, state, readiness, timestamps) and no sites, tasks or
    other detail' — owned projects (the rule-assigned one) are excluded and a
    queue entry carries no sites/tasks/checklists or non-summary attributes."""
    _seed_rule(priority=1, customer="c-1", target=PM_CALLER.subject)
    created = _create_project("c-1", "Owned by rule", key="key-queue-owned")
    assert created.status == 201
    owned_id = created.body["id"]
    set_caller(PM_CALLER)
    result = call("GET", f"{BASE}/unassignedQueue?limit=10")
    assert result.status == 200, result.body
    ids = {entry["id"] for entry in result.body}
    assert owned_id not in ids
    # PROJ_A / PROJ_B remain owner-less (seeded) and are listed.
    assert {str(PROJ_A_ID), str(PROJ_B_ID)} <= ids

    allowed_summary_keys = {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
    for entry in result.body:
        assert set(entry) <= allowed_summary_keys, (
            f"queue entry leaks non-summary attributes: "
            f"{sorted(set(entry) - allowed_summary_keys)}"
        )
        for forbidden in ("sites", "tasks", "checklists", "ownerUserId", "source"):
            assert forbidden not in entry, f"queue entry must not carry '{forbidden}'"
