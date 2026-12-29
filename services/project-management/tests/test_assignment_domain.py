"""Unit tests for ``project_management.domain.assignment`` (tasks 4.1–4.3).

Repository-level tests against the in-memory DSQL fake (the delivered
test-setup pattern): the unassigned queue, the conditional claim/assign/transfer
invariant (exactly one winner), the TM-2 target-coverage guard and the
fail-safe rule evaluation (the five-dimension skip matrix). The true concurrent
OCC race (40001 → jittered retry) is the integration stage (task 12.3); these
tests prove the conditional-UPDATE invariant the race resolves through.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common.events import HubPublishError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps
from project_management.domain import assignment

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)


def _project(
    project_id: str = "proj-1",
    *,
    customer: str = "c-1",
    owner: str | None = None,
    state: str = "active",
    readiness: str = "pending",
    created_at: datetime = NOW,
) -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": "Acme Phase 3",
        "description": None,
        "state": state,
        "source": "orderFeed",
        "created_at": created_at,
        "updated_at": created_at,
        "owner_user_id": owner,
        "execution_readiness": readiness,
    }


def _seed_directory(conn: FakeDSQL) -> None:
    """The identity directory mirror the coverage guard reads (pm-1 and pm-2 are
    active project managers; pm-1 covers c-1/c-2, pm-2 covers c-3)."""
    conn.seed(
        "identity_user",
        [
            {"user_id": "pm-1", "status": "active"},
            {"user_id": "pm-2", "status": "active"},
            {"user_id": "offboarded", "status": "disabled"},
            {"user_id": "pgm-1", "status": "active"},
        ],
    )
    conn.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    conn.seed(
        "identity_user_role",
        [
            {"user_id": "pm-1", "role_id": "role-pm"},
            {"user_id": "pm-2", "role_id": "role-pm"},
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": "pm-1", "customer_key": "c-1"},
            {"user_id": "pm-1", "customer_key": "c-2"},
            {"user_id": "pm-2", "customer_key": "c-3"},
        ],
    )


@pytest.fixture
def conn() -> FakeDSQL:
    connection = FakeDSQL()
    _seed_directory(connection)
    deps.set_provider(FakeDSQLProvider(connection))
    return connection


@pytest.fixture
def provider(conn: FakeDSQL) -> Any:
    # Depends on ``conn`` so the provider is set before it is read.
    return deps.get_provider()


# --------------------------------------------------------------------------
# 4.1 — the unassigned queue + the conditional claim/assign/transfer invariant
# --------------------------------------------------------------------------


def test_unassigned_queue_lists_owner_less_projects_fifo(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed(
        "project_customer_project",
        [
            _project("proj-old", created_at=datetime(2026, 12, 1, tzinfo=UTC)),
            _project("proj-new", created_at=datetime(2026, 12, 10, tzinfo=UTC)),
            _project("proj-owned", owner="pm-1"),  # owned — not in the queue
        ],
    )
    total, page = assignment.list_unassigned_projects(provider, offset=0, limit=10)
    assert total == 2
    # FIFO by created_at ascending.
    assert [row["id"] for row in page] == ["proj-old", "proj-new"]
    assert all(row["owner_user_id"] is None for row in page)


def test_claim_on_unassigned_succeeds_with_history_and_event(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, outbox = assignment.claim_project(provider, project_id="proj-1", actor="pm-1")
    assert row["owner_user_id"] == "pm-1"
    # Exactly one history row (mode claim, previous null, actor pm-1).
    history = conn.tables.get("project_assignment_history", [])
    assert len(history) == 1
    assert history[0]["mode"] == "claim"
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["owner_user_id"] == "pm-1"
    assert history[0]["actor_user_id"] == "pm-1"
    # Exactly one assignment event, subject = the project id.
    assert len(outbox) == 1
    envelope = outbox[0].envelope
    assert envelope["subject"] == "proj-1"
    assert (
        envelope["type"]
        == "galaxy.project-management.CustomerProjectAssignmentChangeEvent"
    )
    assert envelope["data"]["event"]["assignment"]["mode"] == "claim"
    assert envelope["data"]["event"]["assignment"]["ownerUserId"] == "pm-1"


def test_two_claim_race_yields_exactly_one_winner_and_one_history_row(
    conn: FakeDSQL, provider: Any
) -> None:
    """The spec's 'Concurrent claims resolve to one winner' as the conditional-
    UPDATE invariant: the first claimer wins; the second claim on the now-owned
    project matches 0 rows and is refused 409 ``AlreadyClaimed`` with **no
    second history row**. (The true concurrent 40001/OCC retry is task 12.3.)"""
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.claim_project(provider, project_id="proj-1", actor="pm-1")
    assert row["owner_user_id"] == "pm-1"

    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="proj-1", actor="pm-2")
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "AlreadyClaimed"

    # Exactly one winner + exactly one history row (the loser wrote nothing).
    history = conn.tables.get("project_assignment_history", [])
    assert len(history) == 1
    assert history[0]["owner_user_id"] == "pm-1"
    # The owner is unchanged (pm-1), never pm-2.
    reloaded = conn.tables["project_customer_project"][0]
    assert reloaded["owner_user_id"] == "pm-1"


def test_stale_claim_on_owned_project_matches_zero_rows(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="proj-1", actor="pm-2")
    assert exc_info.value.reason == "AlreadyClaimed"
    assert conn.tables.get("project_assignment_history", []) == []


def test_assign_carries_previous_owner_and_state_active(
    conn: FakeDSQL, provider: Any
) -> None:
    # An owned project (previous owner pm-1) is reassigned to pm-2.
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_owner="pm-2",
        actor="pgm-1",
        previous_owner="pm-1",
    )
    assert row["owner_user_id"] == "pm-2"
    history = conn.tables["project_assignment_history"]
    assert len(history) == 1
    assert history[0]["mode"] == "assign"
    assert history[0]["previous_owner_user_id"] == "pm-1"
    assert history[0]["owner_user_id"] == "pm-2"
    assert outbox[0].envelope["data"]["event"]["assignment"]["mode"] == "assign"


def test_assign_with_stale_previous_owner_is_state_conflict(
    conn: FakeDSQL, provider: Any
) -> None:
    # The row's owner moved on (pm-2) but the command carries a stale
    # previousOwner (pm-1): the conditional UPDATE matches 0 rows → 409.
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-2")])
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_owner="pm-1",
            actor="pgm-1",
            previous_owner="pm-1",  # stale — the row is owned by pm-2
        )
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "StateConflict"


def test_transfer_mode_is_recorded(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    row, _ = assignment.transfer_project(
        provider,
        project_id="proj-1",
        target_owner="pm-2",
        actor="pm-1",
        previous_owner="pm-1",
    )
    assert row["owner_user_id"] == "pm-2"
    assert conn.tables["project_assignment_history"][0]["mode"] == "transfer"


def test_claim_on_closed_project_is_refused(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project", [_project("proj-1", owner=None, state="closed")]
    )
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="proj-1", actor="pm-1")
    assert exc_info.value.reason == "ProjectClosed"
    assert conn.tables.get("project_assignment_history", []) == []


def test_claim_on_missing_project_is_404(conn: FakeDSQL, provider: Any) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="ghost", actor="pm-1")
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# --------------------------------------------------------------------------
# 4.2 — the target customer-coverage guard (TM-2)
# --------------------------------------------------------------------------


def test_coverage_guard_passes_for_active_covering_pm(provider: Any) -> None:
    # pm-1 is an active PM covering c-1 — no raise.
    assignment.validate_assignment_target(
        provider, user_id="pm-1", customer_external_id="c-1"
    )


def test_coverage_guard_rejects_uncovered_target(provider: Any) -> None:
    # pm-1 does not cover c-3.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="pm-1", customer_external_id="c-3"
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidTarget"


def test_coverage_guard_rejects_non_pm(provider: Any) -> None:
    # pgm-1 is active but holds no project-manager role.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="pgm-1", customer_external_id="c-1"
        )
    assert exc_info.value.reason == "InvalidTarget"


def test_coverage_guard_rejects_inactive_user(provider: Any) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="offboarded", customer_external_id="c-1"
        )
    assert exc_info.value.reason == "InvalidTarget"


def test_coverage_guard_fails_closed_503_when_directory_unreachable(
    conn: FakeDSQL, provider: Any
) -> None:
    # The directory read fails (DSQL unavailable) → the MANUAL path fails closed
    # with 503 ServiceUnavailable (never assigns unvalidated).
    conn._fail_on = "FROM identity_user"
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="pm-1", customer_external_id="c-1"
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"


# --------------------------------------------------------------------------
# 4.3 — rule evaluation (first-match ordering + the five-dimension skip matrix)
# --------------------------------------------------------------------------


def _rule(
    priority: int, customer: str, target: str, *, active: bool = True
) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "priority": priority,
        "customer_external_id": customer,
        "target_user_id": target,
        "active": active,
        "created_at": NOW,
        "updated_at": NOW,
    }


def test_rule_first_match_wins_by_priority(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [
            _rule(20, "c-1", "pm-2"),  # lower priority (higher number)
            _rule(10, "c-1", "pm-1"),  # first match (lowest priority)
        ],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] == "pm-1"  # the priority-10 rule's target
    assert conn.tables["project_assignment_history"][0]["mode"] == "rule"


def test_rule_no_match_leaves_unassigned(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-9", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1")])
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-9"
    )
    assert assigned is False
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []


def test_rule_inactive_target_leaves_unassigned(conn: FakeDSQL, provider: Any) -> None:
    # The rule targets 'offboarded' (a disabled user) → targetNotActivePm skip.
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "offboarded")])
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None


def test_rule_target_not_covering_leaves_unassigned(
    conn: FakeDSQL, provider: Any
) -> None:
    # pm-2 is an active PM but covers c-3, not the rule's customer c-1 →
    # targetNotCovering skip (TM-2).
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-2")])
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None


def test_rule_directory_outage_fails_safe_to_unassigned(
    conn: FakeDSQL, provider: Any
) -> None:
    # The directory read fails during rule evaluation → targetLookupFailed skip
    # (the rule path fails SAFE, never 503 — creation must not break).
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1")])
    conn._fail_on = "FROM identity_user"
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None


def test_rule_inactive_rule_is_not_evaluated(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", active=False)])
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False  # no active rule matches → noRuleMatch
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None


# --------------------------------------------------------------------------
# m-4469 — rule-path publish after commit (D3 / Flow 2)
# --------------------------------------------------------------------------


def test_rule_assignment_publishes_assignment_event_after_commit(
    conn: FakeDSQL, provider: Any, publisher: Any
) -> None:
    """m-4469 (design D3 / Flow 2): Txn 2's outbox row is published right after
    the rule-mode transaction commits — the CustomerProjectAssignmentChangeEvent
    for a rule-assigned project does not wait for the hub sweeper."""
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1")])
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["subject"] == "proj-1"
    assert (
        envelope["type"]
        == "galaxy.project-management.CustomerProjectAssignmentChangeEvent"
    )
    assert envelope["data"]["event"]["assignment"]["mode"] == "rule"
    assert envelope["data"]["event"]["assignment"]["ownerUserId"] == "pm-1"
    # Published right after commit → the outbox row is marked published.
    assert conn.tables["project_outbox"][0].get("published_at") is not None


class _RaisingPublisher:
    """Attempts the publish, records it, then raises (hub outage)."""

    def __init__(self) -> None:
        self.attempts = 0

    def publish(self, envelope: dict[str, Any]) -> None:
        self.attempts += 1
        raise HubPublishError(500, "hub down")


def test_rule_assignment_publish_failure_stays_fail_safe(
    conn: FakeDSQL, provider: Any
) -> None:
    """m-4469: a publish failure is absorbed — the assignment still commits,
    the rule path returns True (creation is never blocked) and the outbox row
    stays unpublished for the hub sweeper to recover."""
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1")])
    raiser = _RaisingPublisher()
    deps.set_publisher(raiser)
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    assert raiser.attempts == 1
    assert conn.tables["project_customer_project"][0]["owner_user_id"] == "pm-1"
    assert conn.tables["project_outbox"][0].get("published_at") is None


# --------------------------------------------------------------------------
# Rule CRUD (the configuration surface)
# --------------------------------------------------------------------------


def test_rule_crud_roundtrip(conn: FakeDSQL, provider: Any) -> None:
    created = assignment.create_rule(
        provider,
        priority=10,
        customer_external_id="c-1",
        target_user_id="pm-1",
        active=True,
        actor="admin",
    )
    assert created["priority"] == 10
    assert created["customer_external_id"] == "c-1"
    # One rule.create audit entry (TM-5).
    audits = [
        row
        for row in conn.tables.get("identity_audit_entry", [])
        if row.get("action") == "rule.create"
    ]
    assert len(audits) == 1

    fetched = assignment.get_rule(provider, created["id"])
    assert fetched is not None and fetched["id"] == created["id"]

    updated = assignment.update_rule(
        provider,
        rule_id=created["id"],
        priority=10,
        customer_external_id="c-1",
        target_user_id="pm-2",
        active=True,
    )
    assert updated["target_user_id"] == "pm-2"
    assert any(
        row.get("action") == "rule.update"
        for row in conn.tables.get("identity_audit_entry", [])
    )

    assignment.delete_rule(provider, rule_id=created["id"])
    assert assignment.get_rule(provider, created["id"]) is None
    assert any(
        row.get("action") == "rule.delete"
        for row in conn.tables.get("identity_audit_entry", [])
    )


# --------------------------------------------------------------------------
# SQL composition (design §E.0.5 / §F.1; task 8.5)
# --------------------------------------------------------------------------


def _flagged_sql_constructions(source: str) -> list[tuple[int, str]]:
    """The §F.1 SQL-shape approximation over construction nodes in a source."""
    import ast
    import re

    sql_shape = re.compile(
        r"SELECT\b|INSERT\s+INTO|DELETE\s+FROM|UPDATE\s+\S+\s+SET|ORDER\s+BY|WHERE"
    )
    tree = ast.parse(source)
    consts: dict[str, str] = {}
    for node in tree.body:
        val: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            val = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    consts[target.id] = val.value

    def is_static(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.Name):
            return node.id in consts
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return is_static(node.left) and is_static(node.right)
        return False

    def text_of(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id, "<dyn>")
        if isinstance(node, ast.JoinedStr):
            return "".join(
                v.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
                else "<dyn>"
                for v in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return text_of(node.left) + text_of(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return text_of(node.left) + "<dyn>"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "format":
                return text_of(node.func.value) + "<dyn>"
            if node.func.attr == "join":
                return "<dyn>"
        return "<dyn>"

    found: list[tuple[int, str]] = []

    def walk(node: ast.AST) -> None:
        kind: str | None = None
        if isinstance(node, ast.JoinedStr):
            kind = "f-string"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            if is_static(node):
                return  # statically-constant concatenation stays unflagged (§E.1(f))
            kind = "concatenation"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            kind = "percent-format"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("format", "join")
        ):
            kind = f".{node.func.attr}"
        if kind is not None and sql_shape.search(text_of(node)):
            found.append((getattr(node, "lineno", 0), kind))
            return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return found


def test_module_carries_no_flagged_sql_constructions() -> None:
    """Task 8.5 (design §E.0.5 / §E.1(b), §F.1): the domain module composes
    every statement through the validated ``galaxy_common.db`` helpers — no
    f-string or dynamically-concatenated SQL construction remains."""
    from pathlib import Path

    source = Path(assignment.__file__).read_text()
    assert _flagged_sql_constructions(source) == []


# --------------------------------------------------------------------------
# composed-statement goldens (design §E.3; task 8.5)
# --------------------------------------------------------------------------

#: Pre-migration SQL text captured from the module constants before the
#: §E.0.5 migration (m-3184): exact equality proves ``select_from``/
#: ``count_from`` regenerate every statement byte-identically.
_ASSIGNMENT_CONSTANT_GOLDENS: dict[str, str] = {
    "_SELECT_PROJECT_BY_ID": (
        "SELECT id, customer_external_id, name, description, state, source, "
        "created_at, updated_at, owner_user_id, execution_readiness "
        "FROM project_customer_project WHERE id = %s"
    ),
    "_SELECT_UNASSIGNED": (
        "SELECT id, customer_external_id, name, description, state, source, "
        "created_at, updated_at, owner_user_id, execution_readiness "
        "FROM project_customer_project WHERE owner_user_id IS NULL "
        "ORDER BY created_at ASC LIMIT %s OFFSET %s"
    ),
    "_COUNT_UNASSIGNED": (
        "SELECT COUNT(*) FROM project_customer_project WHERE owner_user_id IS NULL"
    ),
    "_SELECT_ACTIVE_RULES": (
        "SELECT id, priority, customer_external_id, target_user_id, active, "
        "created_at, updated_at FROM project_assignment_rule "
        "WHERE active = %s ORDER BY priority ASC"
    ),
    "_SELECT_RULE_BY_ID": (
        "SELECT id, priority, customer_external_id, target_user_id, active, "
        "created_at, updated_at FROM project_assignment_rule WHERE id = %s"
    ),
}

#: The captured count + page statements per list helper for zero, one and all
#: filters (offset 2, limit 5) — parameter order is pinned alongside the text.
_ASSIGNMENT_LIST_GOLDENS: tuple[
    tuple[str, Callable[..., Any], dict[str, Any], list[tuple[str, Any]]], ...
] = (
    (
        "list_rules_zero_filters",
        assignment.list_rules,
        {},
        [
            ("SELECT COUNT(*) FROM project_assignment_rule", ()),
            (
                (
                    "SELECT id, priority, customer_external_id, target_user_id, active, "
                    "created_at, updated_at FROM project_assignment_rule "
                    "ORDER BY priority ASC LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
    (
        "list_rules_active",
        assignment.list_rules,
        {"active": True},
        [
            (
                "SELECT COUNT(*) FROM project_assignment_rule WHERE active = %s",
                (True,),
            ),
            (
                (
                    "SELECT id, priority, customer_external_id, target_user_id, active, "
                    "created_at, updated_at FROM project_assignment_rule "
                    "WHERE active = %s ORDER BY priority ASC LIMIT %s OFFSET %s"
                ),
                (True, 5, 2),
            ),
        ],
    ),
    (
        "list_rules_customer",
        assignment.list_rules,
        {"customer_external_id": "c-1"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_assignment_rule "
                    "WHERE customer_external_id = %s"
                ),
                ("c-1",),
            ),
            (
                (
                    "SELECT id, priority, customer_external_id, target_user_id, active, "
                    "created_at, updated_at FROM project_assignment_rule "
                    "WHERE customer_external_id = %s ORDER BY priority ASC "
                    "LIMIT %s OFFSET %s"
                ),
                ("c-1", 5, 2),
            ),
        ],
    ),
    (
        "list_rules_all_filters",
        assignment.list_rules,
        {"active": True, "customer_external_id": "c-1"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_assignment_rule "
                    "WHERE active = %s AND customer_external_id = %s"
                ),
                (True, "c-1"),
            ),
            (
                (
                    "SELECT id, priority, customer_external_id, target_user_id, active, "
                    "created_at, updated_at FROM project_assignment_rule "
                    "WHERE active = %s AND customer_external_id = %s "
                    "ORDER BY priority ASC LIMIT %s OFFSET %s"
                ),
                (True, "c-1", 5, 2),
            ),
        ],
    ),
    (
        "list_unassigned_projects",
        assignment.list_unassigned_projects,
        {},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_customer_project "
                    "WHERE owner_user_id IS NULL"
                ),
                None,
            ),
            (
                (
                    "SELECT id, customer_external_id, name, description, state, source, "
                    "created_at, updated_at, owner_user_id, execution_readiness "
                    "FROM project_customer_project WHERE owner_user_id IS NULL "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
)


def test_composed_select_constants_match_captured_sql() -> None:
    """Byte-identity proof (§E.3; task 8.5): every migrated SELECT/COUNT
    constant equals the text captured before the migration."""
    for name, expected in _ASSIGNMENT_CONSTANT_GOLDENS.items():
        assert getattr(assignment, name) == expected


@pytest.mark.parametrize(
    ("call", "filters", "expected"),
    [
        (call, filters, expected)
        for _name, call, filters, expected in _ASSIGNMENT_LIST_GOLDENS
    ],
    ids=[name for name, *_rest in _ASSIGNMENT_LIST_GOLDENS],
)
def test_list_helpers_compose_captured_sql(
    call: Callable[..., Any],
    filters: dict[str, Any],
    expected: list[tuple[str, Any]],
) -> None:
    """Byte-identity proof (§E.3; task 8.5): each list helper composes the
    captured count + page statements for zero, one and all filters, with every
    filter value bound in parameter order (limit 5, offset 2 at the tail)."""
    conn = FakeDSQL()
    total, rows = call(FakeDSQLProvider(conn), offset=2, limit=5, **filters)
    assert total == 0
    assert rows == []
    assert conn.executed == expected
