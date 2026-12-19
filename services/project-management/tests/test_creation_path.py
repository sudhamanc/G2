"""Integration tests for the creation-path rule-based assignment (task 8.1).

The shared creation service (order-feed consumer + manual create) instantiates
the checklists in the creation transaction and runs the **fail-safe** rule
evaluation after it commits: a rule match assigns the project at creation (it
never lands in the unassigned queue); no match / a deactivated / a non-covering
target leaves it unassigned (the queue is the recovery path) and creation is
never blocked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from conftest import make_order
from galaxy_common.tmf import TmfApiError  # noqa: F401  (import guard)

from project_management import projection

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
CUSTOMER_REF = "ext-cust-9"
CUSTOMER = "c-1"
PM_SUB = "user-pm"


def _seed_directory(conn: Any, *, pm_status: str = "active") -> None:
    conn.seed("identity_user", [{"user_id": PM_SUB, "status": pm_status}])
    conn.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    conn.seed("identity_user_role", [{"user_id": PM_SUB, "role_id": "role-pm"}])
    conn.seed(
        "identity_customer_assignment",
        [{"user_id": PM_SUB, "customer_key": CUSTOMER}],
    )


def _seed_rule(
    conn: Any, *, customer: str = CUSTOMER, target: str = PM_SUB, priority: int = 10
) -> None:
    conn.seed(
        "project_assignment_rule",
        [
            {
                "id": "rule-1",
                "priority": priority,
                "customer_external_id": customer,
                "target_user_id": target,
                "active": True,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )


def _setup_order(order_client: Any, party_client: Any) -> None:
    order_client.orders[ORDER_ID] = make_order(ORDER_ID, customer=CUSTOMER_REF)
    party_client.resolved[CUSTOMER_REF] = (CUSTOMER, "Acme Corp")


def _unassigned_queue_ids(conn: Any) -> set[str]:
    return {
        str(row["id"])
        for row in conn.tables.get("project_customer_project", [])
        if row.get("owner_user_id") is None
    }


def test_rule_match_assigns_at_creation_not_in_queue(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    _seed_rule(dsql)
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)

    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    project = projects[0]
    assert project["customer_external_id"] == CUSTOMER
    # The rule matched → the project is owned by the target PM at creation.
    assert project["owner_user_id"] == PM_SUB
    # It never lands in the unassigned queue.
    assert str(project["id"]) not in _unassigned_queue_ids(dsql)
    # The assignment is recorded (mode rule) + evented.
    history = dsql.tables.get("project_assignment_history", [])
    assert len(history) == 1
    assert history[0]["mode"] == "rule"
    assert history[0]["owner_user_id"] == PM_SUB


def test_no_rule_match_leaves_project_in_queue(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    # No rule for the customer.
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)

    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    assert projects[0]["owner_user_id"] is None  # unassigned
    assert str(projects[0]["id"]) in _unassigned_queue_ids(dsql)
    # No assignment recorded.
    assert dsql.tables.get("project_assignment_history", []) == []


def test_deactivated_target_leaves_project_unassigned(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    _seed_directory(dsql, pm_status="disabled")  # the target is deactivated
    _seed_rule(dsql)
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)

    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    # Creation succeeded; the project stays unassigned (fail-safe).
    assert projects[0]["owner_user_id"] is None
    assert str(projects[0]["id"]) in _unassigned_queue_ids(dsql)
    assert dsql.tables.get("project_assignment_history", []) == []


def test_non_covering_target_leaves_project_unassigned(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    # The target PM (user-pm2) is active and holds the role but has NO customer
    # assignment covering the project's customer (the dsql fixture only assigns
    # user-pm → c-1, not user-pm2) → the rule path fails safe (targetNotCovering).
    dsql.seed(
        "identity_user",
        [{"user_id": "user-pm2", "status": "active"}],
    )
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": "user-pm2", "role_id": "role-pm"}])
    # No identity_customer_assignment for user-pm2 → does not cover CUSTOMER.
    _seed_rule(dsql, target="user-pm2")
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)

    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    assert projects[0]["owner_user_id"] is None  # fail-safe: unassigned
    assert dsql.tables.get("project_assignment_history", []) == []


def test_double_redelivery_is_a_no_op(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    _seed_rule(dsql)
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)
    first_owner = dsql.tables["project_customer_project"][0]["owner_user_id"]
    first_history = len(dsql.tables.get("project_assignment_history", []))

    # A redelivered creation event observes the committed state — no second
    # project, no second assignment.
    projection.ensure_project(ORDER_ID)
    assert len(dsql.tables["project_customer_project"]) == 1
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == first_owner
    assert len(dsql.tables.get("project_assignment_history", [])) == first_history


def test_rule_change_takes_effect_for_the_next_project(
    dsql: Any, order_client: Any, party_client: Any, vp: Any
) -> None:
    """A rule change is effective for the next project with no redeployment
    (rules are DSQL configuration read at creation time). D2 keeps one active
    orderFeed project per customer, so the first project is closed before the
    next order creates a fresh one."""
    _seed_directory(dsql)
    dsql.seed(
        "identity_user",
        [
            {"user_id": PM_SUB, "status": "active"},
            {"user_id": "user-pm2", "status": "active"},
        ],
    )
    dsql.seed(
        "identity_user_role",
        [
            {"user_id": PM_SUB, "role_id": "role-pm"},
            {"user_id": "user-pm2", "role_id": "role-pm"},
        ],
    )
    dsql.seed(
        "identity_customer_assignment",
        [
            {"user_id": PM_SUB, "customer_key": CUSTOMER},
            {"user_id": "user-pm2", "customer_key": CUSTOMER},
        ],
    )
    _seed_rule(dsql, target=PM_SUB)
    _setup_order(order_client, party_client)

    projection.ensure_project(ORDER_ID)
    first = dsql.tables["project_customer_project"][0]
    assert first["owner_user_id"] == PM_SUB

    # Close the first project (D2 frees the customer for a fresh project) and
    # update the rule to target pm-2 (DSQL configuration — no redeploy).
    first["state"] = "closed"
    dsql.tables["project_assignment_rule"][0]["target_user_id"] = "user-pm2"

    ORDER_ID_2 = "a1b2c3d4-0000-4000-8000-000000000002"
    order_client.orders[ORDER_ID_2] = make_order(ORDER_ID_2, customer=CUSTOMER_REF)
    projection.ensure_project(ORDER_ID_2)

    active = [
        p
        for p in dsql.tables["project_customer_project"]
        if p["customer_external_id"] == CUSTOMER and p["state"] == "active"
    ]
    assert len(active) == 1
    # The fresh project follows the updated rule (pm-2), with no redeployment.
    assert active[0]["owner_user_id"] == "user-pm2"
