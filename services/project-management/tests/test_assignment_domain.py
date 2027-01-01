"""Unit tests for ``project_management.domain.assignment`` (task 4.2).

The ownership core and rule-based assignment against the in-memory DSQL fake
and the directory/policy fakes (the delivered test-setup pattern):

- the unassigned queue (both owner columns null, FIFO);
- the six ownership transitions (``none→group``, ``group→group``,
  ``group→person``, ``person→group``, ``none→person``, claim from a group's
  queue) with their 409s — the conditional ``UPDATE`` is the invariant;
- the caller eligibility guard (active, project-manager role, coverage direct ∪
  group) with its exact ``InvalidTarget`` wordings and the task-target group
  refusal;
- the row-derived authorization inputs (resolved once per request, zero group
  queries for non-opt-in callers, opt-in sets present even when empty);
- group existence before the transaction (``group_exists``) and re-checked
  inside it (``group_exists_in``);
- the in-transaction response-label read (``display_names``/``group_names``,
  a failure rolls back to 503);
- the fail-safe rule path with a person or group target (``targetGroupMissing``,
  actor = the rule id, publish-after-commit contained);
- the rule CRUD helpers (exactly-one target on create and merged patch, group
  target authorized with the dedicated ``target_group=`` parameter and no
  ``targetUserId``);
- the group queue (member ∪ administered groups, admin all, batched group
  names, missing name fallback) and the eligible-target SQL (active, role,
  coverage, group membership, active users minus the task owner, escaped
  search, kind=group admin-only, one batched group-name query per page).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import FakeDirectory, FakePolicyClient
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common.auth import Caller, use_caller
from galaxy_common.events import HubPublishError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, repository
from project_management.domain import assignment

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))


def _project(
    project_id: str = "proj-1",
    *,
    customer: str = "c-1",
    owner: str | None = None,
    owner_group: str | None = None,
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
        "owner_group_id": owner_group,
        "execution_readiness": readiness,
    }


def _seed_directory(conn: FakeDSQL) -> None:
    """The identity directory mirror the eligibility guard reads (pm-1 and pm-2
    are active project managers; pm-1 covers c-1/c-2, pm-2 covers c-3)."""
    conn.seed(
        "identity_user",
        [
            {"user_id": "pm-1", "status": "active"},
            {"user_id": "pm-2", "status": "active"},
            {"user_id": "pm-3", "status": "active"},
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
            {"user_id": "pm-3", "role_id": "role-pm"},
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": "pm-1", "customer_key": "c-1"},
            {"user_id": "pm-1", "customer_key": "c-2"},
            {"user_id": "pm-2", "customer_key": "c-3"},
            {"user_id": "pm-3", "customer_key": "c-1"},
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


@pytest.fixture
def clean_conn() -> FakeDSQL:
    """A FakeDSQL seeded only with the project-manager role (the eligible-target
    tests want full control over the identity_user rows)."""
    connection = FakeDSQL()
    connection.seed(
        "identity_role", [{"id": "role-pm", "name": "customerProjectManager"}]
    )
    deps.set_provider(FakeDSQLProvider(connection))
    return connection


@pytest.fixture
def clean_provider(clean_conn: FakeDSQL) -> Any:
    return deps.get_provider()


class _RecordingMetrics:
    """Records the ``assignment_rule_skipped`` metric with its reason dimension."""

    def __init__(self) -> None:
        self.dimensions: dict[str, Any] = {}
        self.metrics: list[tuple[Any, str, str, int]] = []

    def add_dimension(self, name: str, value: Any) -> None:
        self.dimensions[name] = value

    def add_metric(self, name: str, unit: str, value: int) -> None:
        self.metrics.append((self.dimensions.get("reason"), name, unit, value))


def _skip_warnings(caplog: Any) -> list[Any]:
    return [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and getattr(record, "reason", None) is not None
    ]


# --------------------------------------------------------------------------
# The unassigned queue + the conditional claim/assign/transfer invariant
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
            _project("proj-group", owner_group="g-1"),  # group-owned — not here
        ],
    )
    total, page = assignment.list_unassigned_projects(provider, offset=0, limit=10)
    assert total == 2
    # FIFO by created_at ascending; both owner columns are null.
    assert [row["id"] for row in page] == ["proj-old", "proj-new"]
    assert all(row["owner_user_id"] is None for row in page)
    assert all(row["owner_group_id"] is None for row in page)
    assert repository._UNASSIGNED_WHERE == (
        "owner_user_id IS NULL",
        "owner_group_id IS NULL",
    )


def test_claim_on_unassigned_succeeds_with_history_and_event(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, outbox = assignment.claim_project(provider, project_id="proj-1", actor="pm-1")
    assert row["owner_user_id"] == "pm-1"
    assert row["owner_group_id"] is None
    # Exactly one history row (mode claim, previous null, actor pm-1).
    history = conn.tables.get("project_assignment_history", [])
    assert len(history) == 1
    assert history[0]["mode"] == "claim"
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["previous_owner_group_id"] is None
    assert history[0]["owner_user_id"] == "pm-1"
    assert history[0]["owner_group_id"] is None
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
    assert envelope["data"]["event"]["assignment"]["ownerGroupId"] is None
    # The response labels were read in the transaction (identifier fallback).
    assert row["owner_display_name"] == "pm-1"
    assert row["owner_group_name"] is None


def test_two_claim_race_yields_exactly_one_winner_and_one_history_row(
    conn: FakeDSQL, provider: Any
) -> None:
    """The spec's 'Concurrent claims resolve to one winner' as the conditional-
    UPDATE invariant: the first claimer wins; the second claim on the now-owned
    project matches 0 rows and is refused 409 ``AlreadyClaimed`` with **no
    second history row**."""
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.claim_project(provider, project_id="proj-1", actor="pm-1")
    assert row["owner_user_id"] == "pm-1"

    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="proj-1", actor="pm-2")
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "AlreadyClaimed"
    assert exc_info.value.message == "Project 'proj-1' is already owned"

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


def test_claim_binds_the_callers_member_ids_and_rejects_a_reassigned_group(
    conn: FakeDSQL, provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    """The claim UPDATE binds the caller's member ids (``ANY(%s)``): a member of
    g-1 claims a g-1 project clearing the group; an empty membership list
    matches only an unassigned row; a row reassigned to g-2 the caller does not
    belong to matches nothing -> 409 ``AlreadyClaimed``."""
    directory.memberships["pm-2"] = ["g-1"]
    directory.patch(monkeypatch, assignment)
    conn.seed(
        "project_customer_project",
        [
            _project("proj-group", owner_group="g-1"),
            _project("proj-none", owner=None),
            _project("proj-g2", owner_group="g-2"),
        ],
    )

    # A member of g-1 claims the g-1 project, clearing the group owner.
    row, outbox = assignment.claim_project(
        provider,
        project_id="proj-group",
        actor="pm-2",
        member_group_ids=["g-1"],
    )
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    assert (repository._CLAIM_UPDATE, ("pm-2", "proj-group", ["g-1"])) in conn.executed
    history = conn.tables["project_assignment_history"][0]
    assert history["previous_owner_group_id"] == "g-1"
    assert history["previous_owner_user_id"] is None
    assert history["owner_user_id"] == "pm-2"
    assert history["owner_group_id"] is None
    assert outbox[0].envelope["data"]["event"]["assignment"][
        "previousOwnerGroupId"
    ] == ("g-1")

    # The caller's own memberships resolved once when not passed explicitly.
    count_before = len(conn.tables["project_assignment_history"])
    row2, _ = assignment.claim_project(provider, project_id="proj-none", actor="pm-2")
    assert row2["owner_user_id"] == "pm-2"
    assert len(conn.tables["project_assignment_history"]) == count_before + 1

    # An empty membership list matches only an unassigned row.
    conn.seed(
        "project_customer_project", [_project("proj-group-empty", owner_group="g-1")]
    )
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(
            provider,
            project_id="proj-group-empty",
            actor="pm-2",
            member_group_ids=[],
        )
    assert exc_info.value.reason == "AlreadyClaimed"
    assert (
        repository._CLAIM_UPDATE,
        ("pm-2", "proj-group-empty", []),
    ) in conn.executed
    assert conn.tables["project_customer_project"][-1]["owner_group_id"] == "g-1"

    # A reassigned row (g-2) the caller is not a member of matches nothing.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(
            provider,
            project_id="proj-g2",
            actor="pm-2",
            member_group_ids=["g-1"],
        )
    assert exc_info.value.reason == "AlreadyClaimed"
    row_g2 = next(
        row for row in conn.tables["project_customer_project"] if row["id"] == "proj-g2"
    )
    assert row_g2["owner_group_id"] == "g-2"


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
    assert row["owner_group_id"] is None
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
    assert (
        exc_info.value.message
        == "Project 'proj-1' ownership changed concurrently; re-submit"
    )
    assert conn.tables.get("project_assignment_history", []) == []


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
    assert exc_info.value.message == "Project 'proj-1' is closed and cannot be modified"
    assert conn.tables.get("project_assignment_history", []) == []


def test_claim_on_missing_project_is_404(
    conn: FakeDSQL, provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    directory.patch(monkeypatch, assignment)
    with pytest.raises(TmfApiError) as exc_info:
        assignment.claim_project(provider, project_id="ghost", actor="pm-1")
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# --------------------------------------------------------------------------
# The eligibility guard (active, role, coverage direct ∪ group) + task target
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
    assert exc_info.value.message == "User 'pm-1' does not cover customer 'c-3'"


def test_coverage_guard_rejects_non_pm(provider: Any) -> None:
    # pgm-1 is active but holds no project-manager role.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="pgm-1", customer_external_id="c-1"
        )
    assert exc_info.value.reason == "InvalidTarget"
    assert (
        exc_info.value.message == "User 'pgm-1' does not hold the project-manager role"
    )


def test_coverage_guard_rejects_inactive_user(provider: Any) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(
            provider, user_id="offboarded", customer_external_id="c-1"
        )
    assert exc_info.value.reason == "InvalidTarget"
    assert exc_info.value.message == "User 'offboarded' is not active"


def test_coverage_guard_uses_group_coverage(conn: FakeDSQL, provider: Any) -> None:
    """Coverage is direct ∪ group: pm-2 (direct c-3 only) becomes eligible for
    c-1 through its membership of g-1 covering c-1."""
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed_user_group_member("g-1", "pm-2")
    conn.seed_user_group_customer("g-1", "c-1")
    assignment.validate_assignment_target(
        provider, user_id="pm-2", customer_external_id="c-1"
    )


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
    assert (
        exc_info.value.message
        == "The identity directory is unreachable; the assignment target "
        "cannot be validated"
    )


def test_task_target_group_is_refused_before_the_active_user_check(
    conn: FakeDSQL, provider: Any
) -> None:
    """A task target is always a person: a value that resolves to a user group
    is refused with the pinned message first (even when the id is also an
    inactive identity user row), else the active-user check applies."""
    conn.seed_user_group("g-1", "Connectivity PMs")
    # The same id as an inactive identity_user row: the group check still wins.
    conn.seed_identity_user("g-1", status="disabled")
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(provider, user_id="g-1", task=True)
    assert exc_info.value.reason == "InvalidTarget"
    assert (
        exc_info.value.message
        == "User group 'g-1' is not a person; a task can only be assigned to "
        "a person"
    )

    # An active user passes the task-target check.
    assignment.validate_assignment_target(provider, user_id="pm-1", task=True)

    # An inactive non-group user is refused with the task wording.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_assignment_target(provider, user_id="offboarded", task=True)
    assert exc_info.value.reason == "InvalidTarget"
    assert exc_info.value.message == "User 'offboarded' is not an active user"


# --------------------------------------------------------------------------
# Row-derived authorization inputs (D4 — resolved once per request)
# --------------------------------------------------------------------------


def test_assignment_authorization_non_opt_in_performs_zero_group_queries(
    provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    """No opt-in context for unassigned / person-owned rows and for a group
    target: zero group-scope directory queries and an empty extra context."""
    directory.patch(monkeypatch, assignment)
    unassigned = _project("proj-none")
    person_owned = _project("proj-person", owner="pm-1")

    ctx = assignment.assignment_authorization(
        provider, caller="pm-2", row=unassigned, target_owner="pm-3"
    )
    assert ctx.resource == "UnassignedQueue"
    assert ctx.extra_context == {}
    assert ctx.target_group is None
    assert ctx.member_groups is None
    assert ctx.target_user_groups is None
    assert directory.group_queries == []

    ctx = assignment.assignment_authorization(
        provider, caller="pm-2", row=person_owned, target_owner="pm-3"
    )
    assert ctx.resource == "ProjectRecord"
    assert ctx.extra_context == {"targetOwner": "pm-1"}
    assert ctx.member_groups is None
    assert ctx.target_user_groups is None
    assert directory.group_queries == []

    # A group target (any row) decides on GroupTarget — no group context.
    ctx = assignment.assignment_authorization(
        provider,
        caller="admin",
        row=person_owned,
        target_group_id="g-1",
    )
    assert ctx.resource == "GroupTarget"
    assert ctx.extra_context == {}
    assert ctx.target_group is None
    assert directory.group_queries == []


def test_assignment_authorization_group_owned_resolves_caller_and_target_groups(
    provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    directory.memberships["pm-1"] = ["g-1"]
    directory.administered_groups["pm-1"] = ["g-2"]
    directory.target_user_groups["pm-2"] = ["g-2"]
    directory.patch(monkeypatch, assignment)
    group_owned = _project("proj-group", owner_group="g-2")

    ctx = assignment.assignment_authorization(
        provider, caller="pm-1", row=group_owned, target_owner="pm-2"
    )
    assert ctx.resource == "GroupQueue"
    assert ctx.target_group == "g-2"
    assert ctx.member_groups == ("g-1",)
    assert ctx.administered_groups == ("g-2",)
    assert ctx.target_user_groups == ("g-2",)
    assert ctx.extra_context == {}
    # One group_authority_scope read (member + admin) and one target-group read.
    assert directory.group_queries == ["group_authority_scope", "target_user_group_ids"]

    # Sets are present even when empty (a Cedar set, not an omitted key).
    directory.reset_calls()
    directory.memberships.clear()
    directory.administered_groups.clear()
    directory.target_user_groups.clear()
    ctx = assignment.assignment_authorization(
        provider, caller="pm-1", row=group_owned, target_owner="pm-2"
    )
    assert ctx.member_groups == ()
    assert ctx.administered_groups == ()
    assert ctx.target_user_groups == ()
    assert ctx.member_groups is not None
    assert ctx.target_user_groups is not None
    assert directory.group_queries == ["group_authority_scope", "target_user_group_ids"]


def test_claim_authorization_resolves_memberships_once_for_cedar_and_sql(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """The membership list is resolved once per request and reused as the
    Cedar memberGroups set (present only for a group-owned row) and the claim
    SQL ``ANY(%s)`` bind."""
    directory.memberships["pm-2"] = ["g-1"]
    directory.patch(monkeypatch, assignment)

    ctx = assignment.claim_authorization(
        provider, caller="pm-2", row=_project("proj-none")
    )
    assert ctx.resource == "UnassignedQueue"
    assert ctx.target_group is None
    assert ctx.member_groups is None  # no opt-in context for an unassigned row
    assert ctx.member_group_ids == ("g-1",)
    assert directory.group_queries == ["member_group_ids"]

    directory.reset_calls()
    ctx = assignment.claim_authorization(
        provider, caller="pm-2", row=_project("proj-group", owner_group="g-1")
    )
    assert ctx.resource == "GroupQueue"
    assert ctx.target_group == "g-1"
    assert ctx.member_groups == ("g-1",)
    assert ctx.member_group_ids == ("g-1",)
    assert directory.group_queries == ["member_group_ids"]

    # The resolved list is reused for the claim UPDATE's ANY(%s) bind.
    conn.seed(
        "project_customer_project",
        [_project("proj-group-2", owner_group="g-1")],
    )
    row, _ = assignment.claim_project(
        provider,
        project_id="proj-group-2",
        actor="pm-2",
        member_group_ids=list(ctx.member_group_ids),
    )
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    # No additional group query: the handler resolved it once.
    assert directory.group_queries == ["member_group_ids"]
    assert (
        repository._CLAIM_UPDATE,
        ("pm-2", "proj-group-2", ["g-1"]),
    ) in conn.executed


def test_claim_authorization_empty_membership_set_is_present_for_a_group_row(
    provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    directory.patch(monkeypatch, assignment)
    ctx = assignment.claim_authorization(
        provider, caller="pm-x", row=_project("proj-group", owner_group="g-1")
    )
    assert ctx.member_group_ids == ()
    # The Cedar memberGroups set is present even when empty.
    assert ctx.member_groups == ()
    assert ctx.member_groups is not None
    assert ctx.target_group == "g-1"


def test_group_read_authorization_returns_the_authority_scope_once(
    provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    directory.memberships["pm-1"] = ["g-1"]
    directory.administered_groups["pm-1"] = ["g-2"]
    directory.patch(monkeypatch, assignment)

    scope = assignment.group_read_authorization(
        provider, caller="pm-1", target_group="g-1"
    )
    assert scope.member_groups == ("g-1",)
    assert scope.administered_groups == ("g-2",)
    assert scope.target_group == "g-1"
    assert directory.group_queries == ["group_authority_scope"]

    empty = assignment.group_read_authorization(provider, caller="pm-x")
    assert empty.member_groups == ()
    assert empty.administered_groups == ()
    assert empty.target_group is None
    assert empty.member_groups is not None


@pytest.mark.parametrize(
    "call",
    [
        lambda provider, directory: assignment.claim_authorization(
            provider, caller="pm-1", row=_project("proj-none")
        ),
        lambda provider, directory: assignment.assignment_authorization(
            provider,
            caller="pm-1",
            row=_project("proj-group", owner_group="g-1"),
            target_owner="pm-2",
        ),
        lambda provider, directory: assignment.group_read_authorization(
            provider, caller="pm-1", target_group="g-1"
        ),
    ],
    ids=["claim", "group-owned-assign", "group-read"],
)
def test_authorization_helpers_fail_closed_503_on_directory_failure(
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
    call: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    directory.fail_with = RuntimeError("directory down")
    with pytest.raises(TmfApiError) as exc_info:
        call(provider, directory)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"


# --------------------------------------------------------------------------
# Rule evaluation (first-match ordering + the skip matrix, person or group)
# --------------------------------------------------------------------------


def _rule(
    priority: int,
    customer: str,
    target: str | None = None,
    *,
    target_group: str | None = None,
    r_id: str | None = None,
    active: bool = True,
) -> dict[str, Any]:
    return {
        "id": r_id or str(uuid.uuid4()),
        "priority": priority,
        "customer_external_id": customer,
        "target_user_id": target,
        "target_group_id": target_group,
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
            _rule(20, "c-1", "pm-2", r_id="rule-20"),
            _rule(10, "c-1", "pm-1", r_id="rule-10"),
        ],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] == "pm-1"  # the priority-10 rule's target
    assert row["owner_group_id"] is None
    history = conn.tables["project_assignment_history"][0]
    assert history["mode"] == "rule"
    # The rule id is the actor for both target kinds (ADR-0053 decision 7).
    assert history["actor_user_id"] == "rule-10"


def test_rule_no_match_leaves_unassigned(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-9", owner=None)]
    )
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", r_id="rule-1")])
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
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", "offboarded", r_id="rule-1")],
    )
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
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-2", r_id="rule-1")])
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
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", r_id="rule-1")])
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
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", "pm-1", r_id="rule-1", active=False)],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False  # no active rule matches → noRuleMatch
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None


def test_rule_group_target_assigns_project_to_group_queue(
    conn: FakeDSQL, provider: Any, publisher: Any
) -> None:
    """Spec › A rule targeting a user group assigns the project to the group's
    queue: existence only (no membership or coverage test), mode rule with the
    rule id as actor, and the assignment event carries the group owner pair."""
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", target=None, target_group="g-1", r_id="rule-group-1")],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    row = conn.tables["project_customer_project"][0]
    assert row["owner_group_id"] == "g-1"
    assert row["owner_user_id"] is None

    history = conn.tables["project_assignment_history"]
    assert len(history) == 1
    assert history[0]["mode"] == "rule"
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["previous_owner_group_id"] is None
    assert history[0]["owner_user_id"] is None
    assert history[0]["owner_group_id"] == "g-1"
    assert history[0]["actor_user_id"] == "rule-group-1"

    assert len(publisher.published) == 1
    attention = publisher.published[0]["data"]["event"]["assignment"]
    assert attention["mode"] == "rule"
    assert attention["ownerGroupId"] == "g-1"
    assert attention["ownerUserId"] is None
    assert attention["previousOwnerGroupId"] is None
    assert attention["previousOwnerUserId"] is None
    assert attention["actorUserId"] == "rule-group-1"


def test_rule_group_target_missing_skips_target_group_missing(
    conn: FakeDSQL,
    provider: Any,
    caplog: Any,
    monkeypatch: Any,
) -> None:
    """Spec › A rule whose target group was deleted leaves the project
    unassigned: fail-safe skip ``targetGroupMissing``, assignment_rule_skipped
    metric with the reason dimension and one warning log (project, customer,
    rule id)."""
    caplog.set_level(logging.WARNING, logger="project_management.domain.assignment")
    metrics = _RecordingMetrics()
    monkeypatch.setattr(assignment, "_metrics", metrics)
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", target=None, target_group="g-missing", r_id="rule-1")],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []

    warnings = _skip_warnings(caplog)
    assert len(warnings) == 1
    record = warnings[0]
    assert record.reason == "targetGroupMissing"
    assert record.project_id == "proj-1"
    assert record.customer == "c-1"
    assert record.rule_id == "rule-1"
    assert metrics.metrics == [
        ("targetGroupMissing", "assignment_rule_skipped", "Count", 1)
    ]


def test_rule_group_rechecked_in_transaction_skips_and_rolls_back(
    conn: FakeDSQL, provider: Any, monkeypatch: Any, caplog: Any
) -> None:
    """The group is re-checked inside transaction 2 (``group_exists_in``): a
    group deleted between the pre-check and the write skips ``targetGroupMissing``
    and rolls back (no history, no outbox, owner unchanged)."""
    caplog.set_level(logging.WARNING, logger="project_management.domain.assignment")
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", target=None, target_group="g-1", r_id="rule-1")],
    )
    monkeypatch.setattr(
        assignment, "group_exists", lambda group_id, provider=None: True
    )
    monkeypatch.setattr(assignment, "group_exists_in", lambda conn_, group_id: False)
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []
    assert [record.reason for record in _skip_warnings(caplog)] == [
        "targetGroupMissing"
    ]


def test_rule_group_directory_error_fails_safe(
    conn: FakeDSQL, provider: Any, monkeypatch: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="project_management.domain.assignment")
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", target=None, target_group="g-1", r_id="rule-1")],
    )

    def _raise(group_id: str, provider: Any = None) -> bool:
        raise RuntimeError("directory down")

    monkeypatch.setattr(assignment, "group_exists", _raise)
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is False
    assert conn.tables["project_customer_project"][0]["owner_group_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []
    assert [record.reason for record in _skip_warnings(caplog)] == [
        "targetLookupFailed"
    ]


def test_rule_group_target_checks_existence_only(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """The group target skips the coverage / membership / role checks: only
    existence is tested (group_exists pre + group_exists_in in-transaction)."""
    directory.groups["g-1"] = "Connectivity PMs"
    directory.patch(monkeypatch, assignment)
    conn.seed(
        "project_customer_project", [_project("proj-1", customer="c-1", owner=None)]
    )
    conn.seed(
        "project_assignment_rule",
        [_rule(10, "c-1", target=None, target_group="g-1", r_id="rule-1")],
    )
    assigned = assignment.apply_assignment_rules(
        provider, project_id="proj-1", customer_external_id="c-1"
    )
    assert assigned is True
    row = conn.tables["project_customer_project"][0]
    assert row["owner_group_id"] == "g-1"
    assert row["owner_user_id"] is None
    names = [name for name, _args in directory.calls]
    assert "group_exists" in names
    assert "group_exists_in" in names
    assert "covers_customer" not in names
    assert "is_active_project_manager" not in names
    assert "is_active_user" not in names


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
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", r_id="rule-1")])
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
    assignment_body = envelope["data"]["event"]["assignment"]
    assert assignment_body["mode"] == "rule"
    assert assignment_body["ownerUserId"] == "pm-1"
    assert assignment_body["actorUserId"] == "rule-1"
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
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", r_id="rule-1")])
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
# Rule CRUD (the configuration surface) + merged-pair validation + authorization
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
    assert created["target_user_id"] == "pm-1"
    assert created["target_group_id"] is None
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
    assert updated["target_group_id"] is None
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


def test_rule_create_rejects_both_or_neither_target(
    conn: FakeDSQL, provider: Any
) -> None:
    for target_user, target_group in (("pm-1", "g-1"), (None, None)):
        with pytest.raises(TmfApiError) as exc_info:
            assignment.create_rule(
                provider,
                priority=10,
                customer_external_id="c-1",
                target_user_id=target_user,
                target_group_id=target_group,
                active=True,
            )
        assert exc_info.value.kind is TmfErrorKind.VALIDATION
        assert exc_info.value.reason == "InvalidInput"
        assert (
            exc_info.value.message
            == "Exactly one of targetUserId or targetGroupId is required"
        )
    assert conn.tables.get("project_assignment_rule", []) == []
    assert not any(
        row.get("action") == "rule.create"
        for row in conn.tables.get("identity_audit_entry", [])
    )


def test_rule_create_and_update_group_target_roundtrip(
    conn: FakeDSQL, provider: Any
) -> None:
    created = assignment.create_rule(
        provider,
        priority=10,
        customer_external_id="c-1",
        target_group_id="g-1",
        active=True,
        actor="admin",
    )
    assert created["target_user_id"] is None
    assert created["target_group_id"] == "g-1"
    fetched = assignment.get_rule(provider, created["id"])
    assert fetched is not None and fetched["target_group_id"] == "g-1"

    updated = assignment.update_rule(
        provider,
        rule_id=created["id"],
        priority=20,
        customer_external_id="c-2",
        target_user_id="pm-1",
        target_group_id=None,
        active=True,
    )
    assert updated["target_user_id"] == "pm-1"
    assert updated["target_group_id"] is None
    assert any(
        row.get("action") == "rule.update"
        for row in conn.tables.get("identity_audit_entry", [])
    )


def test_rule_update_rejects_an_invalid_pair_and_leaves_the_row(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_assignment_rule", [_rule(10, "c-1", "pm-1", r_id="rule-1")])
    for target_user, target_group in (("pm-1", "g-1"), (None, None)):
        with pytest.raises(TmfApiError) as exc_info:
            assignment.update_rule(
                provider,
                rule_id="rule-1",
                priority=20,
                customer_external_id="c-2",
                target_user_id=target_user,
                target_group_id=target_group,
                active=False,
            )
        assert exc_info.value.reason == "InvalidInput"
    row = conn.tables["project_assignment_rule"][0]
    assert row["priority"] == 10
    assert row["customer_external_id"] == "c-1"
    assert row["target_user_id"] == "pm-1"
    assert not any(
        entry.get("action") == "rule.update"
        for entry in conn.tables.get("identity_audit_entry", [])
    )


def test_merge_rule_target_validates_the_merged_pair() -> None:
    person_rule = {"target_user_id": "pm-1", "target_group_id": None}
    group_rule = {"target_user_id": None, "target_group_id": "g-1"}

    # Retargeting from a person to a group in one patch clears the person.
    assert assignment.merge_rule_target(
        person_rule, {"targetUserId": None, "targetGroupId": "g-1"}
    ) == (None, "g-1")
    # An empty patch keeps the existing valid pair.
    assert assignment.merge_rule_target(person_rule, {}) == ("pm-1", None)
    assert assignment.merge_rule_target(group_rule, {"priority": 20}) == (None, "g-1")
    # Adding a group target without clearing the person leaves both → 400.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.merge_rule_target(person_rule, {"targetGroupId": "g-1"})
    assert exc_info.value.reason == "InvalidInput"
    # Clearing the only target leaves neither → 400.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.merge_rule_target(person_rule, {"targetUserId": None})
    assert exc_info.value.reason == "InvalidInput"
    with pytest.raises(TmfApiError) as exc_info:
        assignment.merge_rule_target(group_rule, {"targetGroupId": None})
    assert exc_info.value.reason == "InvalidInput"
    # A blank target is refused.
    with pytest.raises(TmfApiError) as exc_info:
        assignment.merge_rule_target(person_rule, {"targetUserId": "   "})
    assert exc_info.value.reason == "InvalidInput"


def _seed_pgm_directory(conn: FakeDSQL) -> None:
    """pgm-1 supervises user-pm (who covers c-1)."""
    conn.seed(
        "identity_user",
        [
            {"user_id": "user-pgm", "status": "active"},
            {"user_id": "user-pm", "status": "active"},
        ],
    )
    conn.seed("identity_user_role", [{"user_id": "user-pm", "role_id": "role-pm"}])
    conn.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm", "customer_key": "c-1"}],
    )
    conn.seed(
        "identity_program_assignment",
        [
            {
                "id": "pa-1",
                "program_manager_user_id": "user-pgm",
                "project_manager_user_id": "user-pm",
                "assigned_at": NOW,
            }
        ],
    )


def test_authorize_rule_scope_uses_dedicated_target_group_and_no_target_user(
    conn: FakeDSQL, provider: Any, vp: FakePolicyClient
) -> None:
    """m-5733/m-5755: a group-target rule passes the dedicated ``target_group=``
    parameter (context ``targetGroup``) and no ``targetUserId`` — never through
    ``extra_context`` (which would raise ValueError before any VP call). A
    person target keeps ``extra_context={"targetUserId": …}``."""
    _seed_pgm_directory(conn)

    # Admin: allowed on a group target; context carries targetGroup only.
    with use_caller(ADMIN):
        assignment.authorize_rule_scope(
            provider,
            customer="c-1",
            target_group_id="g-1",
            rule_id="rule-1",
            vp_client=vp,
        )
    call = vp.calls[-1]
    assert call["resource"]["entityType"] == "ProjectAssignmentRule"
    assert call["context"]["targetGroup"] == {"string": "g-1"}
    assert "targetUserId" not in call["context"]

    # Program manager on a group target: implicit deny (no targetUserId guard)
    # → 403, with the group context and no targetUserId.
    before = len(vp.calls)
    with use_caller(PGM), pytest.raises(TmfApiError) as exc_info:
        assignment.authorize_rule_scope(
            provider,
            customer="c-1",
            target_group_id="g-1",
            rule_id="rule-1",
            vp_client=vp,
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert len(vp.calls) == before + 1
    call = vp.calls[-1]
    assert call["context"]["targetGroup"] == {"string": "g-1"}
    assert "targetUserId" not in call["context"]

    # Program manager on an in-scope person target: allowed via targetUserId.
    with use_caller(PGM):
        assignment.authorize_rule_scope(
            provider,
            customer="c-1",
            target_user_id="user-pm",
            rule_id="rule-1",
            vp_client=vp,
        )
    call = vp.calls[-1]
    assert call["context"]["targetUserId"] == {"string": "user-pm"}
    assert "targetGroup" not in call["context"]

    # Both or neither target fails before any VP call.
    before = len(vp.calls)
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assignment.authorize_rule_scope(
            provider,
            customer="c-1",
            target_user_id="user-pm",
            target_group_id="g-1",
            vp_client=vp,
        )
    assert exc_info.value.reason == "InvalidInput"
    assert len(vp.calls) == before


# --------------------------------------------------------------------------
# The six ownership transitions + group existence + response labels
# --------------------------------------------------------------------------


def _assert_history(
    conn: FakeDSQL,
    *,
    previous_user: str | None,
    previous_group: str | None,
    owner_user: str | None,
    owner_group: str | None,
    mode: str,
    actor: str,
) -> None:
    history = conn.tables.get("project_assignment_history", [])
    assert len(history) == 1
    row = history[0]
    assert row["previous_owner_user_id"] == previous_user
    assert row["previous_owner_group_id"] == previous_group
    assert row["owner_user_id"] == owner_user
    assert row["owner_group_id"] == owner_group
    assert row["mode"] == mode
    assert row["actor_user_id"] == actor


def _assert_event(
    outbox: list[Any],
    *,
    previous_user: str | None,
    previous_group: str | None,
    owner_user: str | None,
    owner_group: str | None,
    mode: str,
) -> None:
    assert len(outbox) == 1
    body = outbox[0].envelope["data"]["event"]["assignment"]
    assert body["previousOwnerUserId"] == previous_user
    assert body["previousOwnerGroupId"] == previous_group
    assert body["ownerUserId"] == owner_user
    assert body["ownerGroupId"] == owner_group
    assert body["mode"] == mode


def test_transition_none_to_group(conn: FakeDSQL, provider: Any) -> None:
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_group_id="g-1",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_group_id"] == "g-1"
    assert row["owner_user_id"] is None
    assert row["owner_group_name"] == "Connectivity PMs"
    assert row["owner_display_name"] == "Connectivity PMs"
    _assert_history(
        conn,
        previous_user=None,
        previous_group=None,
        owner_user=None,
        owner_group="g-1",
        mode="assign",
        actor="admin",
    )
    _assert_event(
        outbox,
        previous_user=None,
        previous_group=None,
        owner_user=None,
        owner_group="g-1",
        mode="assign",
    )


def test_transition_group_to_group(conn: FakeDSQL, provider: Any) -> None:
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed_user_group("g-2", "Field Services")
    conn.seed("project_customer_project", [_project("proj-1", owner_group="g-1")])
    row, outbox = assignment.transfer_project(
        provider,
        project_id="proj-1",
        target_group_id="g-2",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id="g-1",
    )
    assert row["owner_group_id"] == "g-2"
    assert row["owner_user_id"] is None
    assert row["owner_group_name"] == "Field Services"
    _assert_history(
        conn,
        previous_user=None,
        previous_group="g-1",
        owner_user=None,
        owner_group="g-2",
        mode="transfer",
        actor="admin",
    )
    _assert_event(
        outbox,
        previous_user=None,
        previous_group="g-1",
        owner_user=None,
        owner_group="g-2",
        mode="transfer",
    )


def test_transition_group_to_person(conn: FakeDSQL, provider: Any) -> None:
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed("project_customer_project", [_project("proj-1", owner_group="g-1")])
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_owner="pm-2",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id="g-1",
    )
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    _assert_history(
        conn,
        previous_user=None,
        previous_group="g-1",
        owner_user="pm-2",
        owner_group=None,
        mode="assign",
        actor="admin",
    )
    _assert_event(
        outbox,
        previous_user=None,
        previous_group="g-1",
        owner_user="pm-2",
        owner_group=None,
        mode="assign",
    )


def test_transition_person_to_group(conn: FakeDSQL, provider: Any) -> None:
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_group_id="g-1",
        actor="admin",
        previous_owner_user_id="pm-1",
        previous_owner_group_id=None,
    )
    assert row["owner_group_id"] == "g-1"
    assert row["owner_user_id"] is None
    _assert_history(
        conn,
        previous_user="pm-1",
        previous_group=None,
        owner_user=None,
        owner_group="g-1",
        mode="assign",
        actor="admin",
    )
    _assert_event(
        outbox,
        previous_user="pm-1",
        previous_group=None,
        owner_user=None,
        owner_group="g-1",
        mode="assign",
    )


def test_transition_none_to_person(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_owner="pm-1",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_user_id"] == "pm-1"
    assert row["owner_group_id"] is None
    _assert_history(
        conn,
        previous_user=None,
        previous_group=None,
        owner_user="pm-1",
        owner_group=None,
        mode="assign",
        actor="admin",
    )
    _assert_event(
        outbox,
        previous_user=None,
        previous_group=None,
        owner_user="pm-1",
        owner_group=None,
        mode="assign",
    )


def test_transition_stale_previous_pair_is_state_conflict(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed("project_customer_project", [_project("proj-1", owner_group="g-1")])
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_owner="pm-2",
            actor="admin",
            previous_owner_user_id="pm-1",  # stale: the row is group-owned
            previous_owner_group_id=None,
        )
    assert exc_info.value.reason == "StateConflict"
    assert conn.tables["project_customer_project"][0]["owner_group_id"] == "g-1"
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []

    # A stale previous group pair is refused too (the row is person-owned).
    conn.tables["project_customer_project"][0]["owner_group_id"] = None
    conn.tables["project_customer_project"][0]["owner_user_id"] = "pm-1"
    with pytest.raises(TmfApiError) as exc_info:
        assignment.transfer_project(
            provider,
            project_id="proj-1",
            target_group_id="g-1",
            actor="admin",
            previous_owner_user_id=None,
            previous_owner_group_id="g-1",  # stale
        )
    assert exc_info.value.reason == "StateConflict"
    assert conn.tables["project_customer_project"][0]["owner_user_id"] == "pm-1"
    assert conn.tables.get("project_assignment_history", []) == []


def test_assign_command_target_must_be_exactly_one(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    for target_owner, target_group in (("pm-1", "g-1"), (None, None)):
        with pytest.raises(TmfApiError) as exc_info:
            assignment.assign_project(
                provider,
                project_id="proj-1",
                target_owner=target_owner,
                target_group_id=target_group,
                actor="admin",
                previous_owner_user_id=None,
                previous_owner_group_id=None,
            )
        assert exc_info.value.reason == "InvalidInput"
        assert (
            exc_info.value.message
            == "Exactly one of targetOwner or targetGroupId is required"
        )
    assert conn.tables["project_customer_project"][0]["owner_user_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []


def test_assign_group_missing_before_transaction_is_400(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    conn.executed.clear()
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_group_id="g-x",
            actor="admin",
            previous_owner_user_id=None,
            previous_owner_group_id=None,
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidTarget"
    assert exc_info.value.message == "User group 'g-x' does not exist"
    # The pre-transaction check refused before any SQL ran (no transaction).
    assert conn.executed == []
    assert directory.group_queries == ["group_exists"]
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []


def test_assign_group_missing_inside_transaction_rolls_back(
    conn: FakeDSQL, provider: Any, monkeypatch: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    monkeypatch.setattr(
        assignment, "group_exists", lambda group_id, provider=None: True
    )
    monkeypatch.setattr(assignment, "group_exists_in", lambda conn_, group_id: False)
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_group_id="g-1",
            actor="admin",
            previous_owner_user_id=None,
            previous_owner_group_id=None,
        )
    assert exc_info.value.reason == "InvalidTarget"
    assert exc_info.value.message == "User group 'g-1' does not exist"
    # The transaction opened (re-load) but wrote nothing (rolled back).
    assert any(sql.startswith("SELECT") for sql, _params in conn.executed)
    assert not any(sql.startswith("UPDATE") for sql, _params in conn.executed)
    assert not any(sql.startswith("INSERT") for sql, _params in conn.executed)
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []


def test_assign_group_pre_check_directory_error_is_503(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    directory.fail_with = RuntimeError("directory down")
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_group_id="g-1",
            actor="admin",
            previous_owner_user_id=None,
            previous_owner_group_id=None,
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"
    assert conn.tables["project_customer_project"][0]["owner_group_id"] is None


def test_assign_group_target_needs_no_coverage_check(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """A group target is not filtered by customer coverage or membership: only
    its existence (pre + in-transaction) is tested, and the response label is
    the group name."""
    directory.groups["g-1"] = "Connectivity PMs"
    directory.patch(monkeypatch, assignment)
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_group_id="g-1",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_group_id"] == "g-1"
    assert row["owner_user_id"] is None
    assert row["owner_group_name"] == "Connectivity PMs"
    assert row["owner_display_name"] == "Connectivity PMs"
    names = [name for name, _args in directory.calls]
    assert "group_exists" in names
    assert "group_exists_in" in names
    assert "covers_customer" not in names
    assert "is_active_project_manager" not in names
    assert "is_active_user" not in names


def test_assign_response_label_person_from_directory(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.display_labels["pm-2"] = "pm-2@example.internal"
    directory.patch(monkeypatch, assignment)
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_owner="pm-2",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_display_name"] == "pm-2@example.internal"
    assert row["owner_group_name"] is None
    display_calls = [args for name, args in directory.calls if name == "display_names"]
    assert len(display_calls) == 1
    assert directory.group_queries == []  # display_names is not a group-scope read


def test_assign_response_label_falls_back_to_identifier(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_owner="pm-noemail",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_display_name"] == "pm-noemail"
    assert row["owner_group_name"] is None


def test_assign_response_label_group_falls_back_to_group_identifier(
    conn: FakeDSQL, provider: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        assignment, "group_exists", lambda group_id, provider=None: True
    )
    monkeypatch.setattr(assignment, "group_exists_in", lambda conn_, group_id: True)
    monkeypatch.setattr(assignment, "group_names", lambda ids, provider=None: {})
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    row, _ = assignment.assign_project(
        provider,
        project_id="proj-1",
        target_group_id="g-9",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=None,
    )
    assert row["owner_group_id"] == "g-9"
    assert row["owner_group_name"] == "g-9"
    assert row["owner_display_name"] == "g-9"


def test_assign_label_directory_failure_rolls_back_to_503(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """The response label is read inside the write transaction: a directory
    failure rolls back the ownership change to 503 (owner unchanged, no
    history, no outbox row)."""
    directory.patch(monkeypatch, assignment)
    directory.fail_with = RuntimeError("directory down")
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    with pytest.raises(TmfApiError) as exc_info:
        assignment.assign_project(
            provider,
            project_id="proj-1",
            target_owner="pm-2",
            actor="admin",
            previous_owner_user_id=None,
            previous_owner_group_id=None,
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"
    row = conn.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert conn.tables.get("project_assignment_history", []) == []
    assert conn.tables.get("project_outbox", []) == []


# --------------------------------------------------------------------------
# The group queue read (list_group_queue)
# --------------------------------------------------------------------------


def _seed_group_queue(conn: FakeDSQL) -> None:
    conn.seed(
        "project_customer_project",
        [
            _project(
                "proj-a",
                owner_group="g-1",
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
            _project(
                "proj-b",
                owner_group="g-2",
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
            _project(
                "proj-c",
                owner_group="g-1",
                created_at=datetime(2026, 12, 3, tzinfo=UTC),
            ),
            _project("proj-none", owner=None),
            _project("proj-person", owner="pm-1"),
        ],
    )


def test_list_group_queue_scope_is_member_union_administered(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.memberships["pm-2"] = ["g-1"]
    directory.administered_groups["pm-2"] = ["g-2"]
    directory.groups = {"g-1": "Connectivity PMs"}  # g-2's name row is missing
    directory.patch(monkeypatch, assignment)
    _seed_group_queue(conn)

    total, rows = assignment.list_group_queue(
        provider, offset=0, limit=10, caller="pm-2"
    )
    assert total == 3
    # FIFO by created_at ASC (id tie-breaker); g-1 ∪ g-2 only.
    assert [row["id"] for row in rows] == ["proj-a", "proj-b", "proj-c"]
    assert [row["owner_group_name"] for row in rows] == [
        "Connectivity PMs",
        "g-2",  # missing directory name falls back to the group identifier
        "Connectivity PMs",
    ]
    assert directory.group_queries == ["group_authority_scope", "group_names"]
    name_calls = [args for name, args in directory.calls if name == "group_names"]
    assert len(name_calls) == 1  # one batched query for the page's distinct groups


def test_list_group_queue_admin_sees_every_group(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.groups = {"g-1": "Connectivity PMs", "g-2": "Field Services"}
    directory.patch(monkeypatch, assignment)
    _seed_group_queue(conn)

    total, rows = assignment.list_group_queue(provider, offset=0, limit=10, admin=True)
    assert total == 3
    assert {row["id"] for row in rows} == {"proj-a", "proj-b", "proj-c"}
    assert [row["owner_group_name"] for row in rows] == [
        "Connectivity PMs",
        "Field Services",
        "Connectivity PMs",
    ]
    assert "group_authority_scope" not in directory.group_queries
    assert directory.group_queries == ["group_names"]


def test_list_group_queue_named_group_filter(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.groups = {"g-1": "Connectivity PMs"}
    directory.patch(monkeypatch, assignment)
    _seed_group_queue(conn)
    total, rows = assignment.list_group_queue(
        provider, offset=0, limit=10, group_id="g-1"
    )
    assert total == 2
    assert [row["id"] for row in rows] == ["proj-a", "proj-c"]
    assert [row["owner_group_name"] for row in rows] == [
        "Connectivity PMs",
        "Connectivity PMs",
    ]
    assert directory.group_queries == ["group_names"]


def test_list_group_queue_empty_caller_matches_nothing_and_skips_name_query(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    _seed_group_queue(conn)
    total, rows = assignment.list_group_queue(
        provider, offset=0, limit=10, caller="pm-x"
    )
    assert total == 0
    assert rows == []
    # No rows -> no batched group-name query.
    assert "group_names" not in directory.group_queries
    assert directory.group_queries == ["group_authority_scope"]


def test_list_group_queue_directory_failure_is_503(
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    directory.patch(monkeypatch, assignment)
    directory.fail_with = RuntimeError("directory down")
    with pytest.raises(TmfApiError) as exc_info:
        assignment.list_group_queue(provider, offset=0, limit=10, caller="pm-1")
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"


# --------------------------------------------------------------------------
# Eligible targets (list_eligible_targets) — D6 / ADV-2
# --------------------------------------------------------------------------


def _seed_eligible_targets(conn: FakeDSQL) -> None:
    """Users for the eligible-target SQL: e-pm1 covers c-x directly with no
    group; e-pm2 covers c-x only through group g-elig; e-nocover covers c-y;
    e-ops holds no role; e-inactive is disabled."""
    conn.seed_identity_user("e-pm1", email="pm-1@example.internal")
    conn.seed_identity_user("e-pm2", email="pm-2@example.internal")
    conn.seed_identity_user("e-nocover", email="nocover@example.internal")
    conn.seed_identity_user("e-ops", email="ops@example.internal")
    conn.seed_identity_user(
        "e-inactive", email="inactive@example.internal", status="disabled"
    )
    conn.seed(
        "identity_user_role",
        [
            {"user_id": user_id, "role_id": "role-pm"}
            for user_id in ("e-pm1", "e-pm2", "e-nocover", "e-inactive")
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": "e-pm1", "customer_key": "c-x"},
            {"user_id": "e-nocover", "customer_key": "c-y"},
            {"user_id": "e-inactive", "customer_key": "c-x"},
        ],
    )
    conn.seed_user_group("g-elig", "Connectivity PMs")
    conn.seed_user_group_member("g-elig", "e-pm2")
    conn.seed_user_group_customer("g-elig", "c-x")


def test_eligible_person_list_excludes_ineligible_and_batches_group_names(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    _seed_eligible_targets(clean_conn)
    directory.user_group_names["e-pm2"] = [("g-elig", "Connectivity PMs")]
    directory.patch(monkeypatch, assignment)

    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-x",
    )
    assert total == 2
    assert [entry["id"] for entry in entries] == ["e-pm1", "e-pm2"]
    assert entries[0]["displayName"] == "pm-1@example.internal"
    assert "userGroups" not in entries[0]
    assert entries[1]["displayName"] == "pm-2@example.internal"
    assert entries[1]["userGroups"] == [{"id": "g-elig", "name": "Connectivity PMs"}]
    # Inactive, non-PM and non-covering users never appear.
    ids = {entry["id"] for entry in entries}
    assert ids.isdisjoint({"e-nocover", "e-ops", "e-inactive"})
    # One batched group-name query for the page.
    assert directory.group_queries == ["group_names_for_users"]
    assert [name for name, _args in directory.calls].count("group_names_for_users") == 1


def test_eligible_target_search_matches_display_name_and_group_name(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    _seed_eligible_targets(clean_conn)
    # e-pm2 is matched via its group name even though its email is pm-2@...
    directory.user_group_names["e-pm2"] = [("g-elig", "Connectivity PMs")]
    directory.patch(monkeypatch, assignment)

    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-x",
        search="Connectivity",
    )
    assert total == 1
    assert entries[0]["id"] == "e-pm2"

    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-x",
        search="pm-1@",
    )
    assert total == 1
    assert entries[0]["id"] == "e-pm1"


def test_eligible_person_list_for_the_owning_groups_admin_filters_to_members(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """The owning group's administrator sees only eligible members of that
    group (the group-membership EXISTS predicate bound to the group id)."""
    _seed_eligible_targets(clean_conn)
    directory.user_group_names["e-pm2"] = [("g-elig", "Connectivity PMs")]
    directory.patch(monkeypatch, assignment)
    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-x",
        group_filter_id="g-elig",
    )
    assert total == 1
    assert [entry["id"] for entry in entries] == ["e-pm2"]
    assert entries[0]["userGroups"] == [{"id": "g-elig", "name": "Connectivity PMs"}]


def test_eligible_target_search_escapes_percent_underscore_and_backslash(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """ADV-2: ``escape_like`` escapes ``%``, ``_`` and ``\\`` so each is
    matched literally (never as a wildcard)."""
    for user_id, display_name in (
        ("e-percent", "100% Coverage"),
        ("e-x", "100X Coverage"),
        ("e-under", "a_b label"),
        ("e-under-x", "axb label"),
        ("e-slash", r"c\d label"),
        ("e-slash-x", "cd label"),
    ):
        clean_conn.seed_identity_user(user_id, display_name=display_name)
        clean_conn.seed(
            "identity_user_role", [{"user_id": user_id, "role_id": "role-pm"}]
        )
        clean_conn.seed(
            "identity_customer_assignment",
            [{"user_id": user_id, "customer_key": "c-esc"}],
        )
    directory.patch(monkeypatch, assignment)

    percent_total, percent_entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-esc",
        search="100%",
    )
    assert percent_total == 1
    assert percent_entries[0]["id"] == "e-percent"

    under_total, under_entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-esc",
        search="a_b",
    )
    assert under_total == 1
    assert under_entries[0]["id"] == "e-under"

    slash_total, slash_entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-esc",
        search=r"c\d",
    )
    assert slash_total == 1
    assert slash_entries[0]["id"] == "e-slash"


def test_eligible_task_targets_exclude_the_current_owner_and_inactive_users(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    _seed_eligible_targets(clean_conn)
    directory.patch(monkeypatch, assignment)
    # Task targets are any active user other than the task's current owner.
    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        task=True,
        task_owner_user_id="e-pm1",
    )
    assert total == 3
    ids = {entry["id"] for entry in entries}
    assert ids == {"e-pm2", "e-nocover", "e-ops"}  # active; excludes the owner
    assert "e-inactive" not in ids
    assert "e-pm1" not in ids
    # An active user without the project-manager role is offered for a task.
    assert "e-ops" in ids


def test_eligible_targets_kind_group_is_admin_only_and_lists_groups(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    clean_conn.seed_user_group("g-1", "Connectivity PMs")
    clean_conn.seed_user_group("g-2", "Field Services")
    directory.patch(monkeypatch, assignment)

    with pytest.raises(TmfApiError) as exc_info:
        assignment.list_eligible_targets(
            clean_provider, offset=0, limit=10, kind="group", is_admin=False
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION

    total, entries = assignment.list_eligible_targets(
        clean_provider, offset=0, limit=10, kind="group", is_admin=True
    )
    assert total == 2
    assert [entry["id"] for entry in entries] == ["g-1", "g-2"]
    assert [entry["displayName"] for entry in entries] == [
        "Connectivity PMs",
        "Field Services",
    ]
    assert all(entry["kind"] == "group" for entry in entries)
    assert all("userGroups" not in entry for entry in entries)


def test_eligible_target_search_bounds_are_validated(
    clean_provider: Any, directory: FakeDirectory, monkeypatch: Any
) -> None:
    directory.patch(monkeypatch, assignment)
    for search in ("   ", "a" * 101):
        with pytest.raises(TmfApiError) as exc_info:
            assignment.list_eligible_targets(
                clean_provider,
                offset=0,
                limit=10,
                kind="person",
                customer_external_id="c-x",
                search=search,
            )
        assert exc_info.value.reason == "InvalidInput"
        assert exc_info.value.message == "search must be between 1 and 100 characters"


def test_eligible_target_empty_page_issues_no_group_name_query(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    _seed_eligible_targets(clean_conn)
    directory.patch(monkeypatch, assignment)
    total, entries = assignment.list_eligible_targets(
        clean_provider,
        offset=0,
        limit=10,
        kind="person",
        customer_external_id="c-none",
    )
    assert total == 0
    assert entries == []
    assert directory.group_queries == []


def test_eligible_target_unreadable_directory_is_503(
    clean_conn: FakeDSQL,
    clean_provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    _seed_eligible_targets(clean_conn)
    directory.patch(monkeypatch, assignment)
    directory.fail_with = RuntimeError("directory down")
    with pytest.raises(TmfApiError) as exc_info:
        assignment.list_eligible_targets(
            clean_provider,
            offset=0,
            limit=10,
            kind="person",
            customer_external_id="c-x",
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"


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


def test_list_helpers_compose_the_repository_statements() -> None:
    """The domain list helpers delegate to the 4.1 repository constants: the
    executed SQL is the repository statement with the same bound parameters
    (offset 2, limit 5 at the tail)."""
    conn = FakeDSQL()
    provider = FakeDSQLProvider(conn)

    total, rows = assignment.list_rules(
        provider, offset=2, limit=5, active=True, customer_external_id="c-1"
    )
    assert total == 0 and rows == []
    assert conn.executed == [
        (
            (
                "SELECT COUNT(*) FROM project_assignment_rule "
                "WHERE active = %s AND customer_external_id = %s"
            ),
            (True, "c-1"),
        ),
        (
            (
                "SELECT id, priority, customer_external_id, target_user_id, "
                "target_group_id, active, created_at, updated_at "
                "FROM project_assignment_rule "
                "WHERE active = %s AND customer_external_id = %s "
                "ORDER BY priority ASC LIMIT %s OFFSET %s"
            ),
            (True, "c-1", 5, 2),
        ),
    ]

    conn.executed.clear()
    total, rows = assignment.list_unassigned_projects(provider, offset=2, limit=5)
    assert total == 0 and rows == []
    assert conn.executed == [
        (
            (
                "SELECT COUNT(*) FROM project_customer_project "
                "WHERE owner_user_id IS NULL AND owner_group_id IS NULL"
            ),
            None,
        ),
        (
            (
                repository._SELECT_PROJECT
                + " WHERE owner_user_id IS NULL AND owner_group_id IS NULL "
                "ORDER BY created_at ASC LIMIT %s OFFSET %s"
            ),
            (5, 2),
        ),
    ]

    conn.executed.clear()
    assert assignment.count_unassigned_projects(provider) == 0
    assert conn.executed == [
        (
            (
                "SELECT COUNT(*) FROM project_customer_project "
                "WHERE owner_user_id IS NULL AND owner_group_id IS NULL"
            ),
            None,
        )
    ]

    conn.executed.clear()
    active_rules = assignment.list_active_rules(provider)
    assert active_rules == []
    assert conn.executed == [
        (
            (
                "SELECT id, priority, customer_external_id, target_user_id, "
                "target_group_id, active, created_at, updated_at "
                "FROM project_assignment_rule WHERE active = %s "
                "ORDER BY priority ASC"
            ),
            (True,),
        )
    ]


def test_rule_pair_validation_rejects_blank_values() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_rule_target_pair("   ", None)
    assert exc_info.value.reason == "InvalidInput"
    with pytest.raises(TmfApiError) as exc_info:
        assignment.validate_rule_target_pair(None, " ")
    assert exc_info.value.reason == "InvalidInput"
    assert assignment.validate_rule_target_pair("pm-1", None) == ("pm-1", None)
    assert assignment.validate_rule_target_pair(None, "g-1") == (None, "g-1")


# --------------------------------------------------------------------------
# D-1 — psycopg uuid.UUID values from the uuid columns (owner_group_id,
# previous_owner_group_id, target_group_id) must be strings at the event and
# resource boundaries
# --------------------------------------------------------------------------


def test_claim_from_group_with_uuid_owner_group_id_stringifies_history_and_event(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """A group-owned project loaded from PostgreSQL carries owner_group_id as a
    uuid.UUID: the claim history and the assignment event must carry the string
    form (the event payload is JSON-serialized)."""
    directory.patch(monkeypatch, assignment)
    group_id = uuid.uuid4()
    conn.seed(
        "project_customer_project",
        [_project("proj-uuid", owner_group=group_id)],
    )
    row, outbox = assignment.claim_project(
        provider,
        project_id="proj-uuid",
        actor="pm-2",
        member_group_ids=[str(group_id)],
    )
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    history = conn.tables["project_assignment_history"][0]
    assert history["previous_owner_group_id"] == str(group_id)
    assert isinstance(history["previous_owner_group_id"], str)
    assignment_body = outbox[0].envelope["data"]["event"]["assignment"]
    assert assignment_body["previousOwnerGroupId"] == str(group_id)
    assert isinstance(assignment_body["previousOwnerGroupId"], str)


def test_assign_from_group_with_uuid_previous_group_stringifies_history_and_event(
    conn: FakeDSQL,
    provider: Any,
    directory: FakeDirectory,
    monkeypatch: Any,
) -> None:
    """Assigning a group-owned project to a person: the UUID previous group id
    loaded from the row is carried as a string in the history and the event."""
    directory.patch(monkeypatch, assignment)
    group_id = uuid.uuid4()
    conn.seed(
        "project_customer_project",
        [_project("proj-uuid", owner_group=group_id)],
    )
    row, outbox = assignment.assign_project(
        provider,
        project_id="proj-uuid",
        target_owner="pm-2",
        actor="admin",
        previous_owner_user_id=None,
        previous_owner_group_id=group_id,
    )
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    history = conn.tables["project_assignment_history"][0]
    assert history["previous_owner_group_id"] == str(group_id)
    assert isinstance(history["previous_owner_group_id"], str)
    assignment_body = outbox[0].envelope["data"]["event"]["assignment"]
    assert assignment_body["previousOwnerGroupId"] == str(group_id)
    assert isinstance(assignment_body["previousOwnerGroupId"], str)


def test_merge_rule_target_and_pair_validation_accept_uuid_group_ids() -> None:
    """A rule row loaded from PostgreSQL carries target_group_id as uuid.UUID:
    the merged-pair validation and the dedicated target_group= context must
    accept it and return the string id."""
    group_id = uuid.uuid4()
    existing = {"target_user_id": None, "target_group_id": group_id}
    assert assignment.merge_rule_target(existing, {"priority": 20}) == (
        None,
        str(group_id),
    )
    assert assignment.validate_rule_target_pair(None, group_id) == (
        None,
        str(group_id),
    )


def test_authorize_rule_scope_accepts_a_uuid_target_group(
    provider: Any, vp: FakePolicyClient
) -> None:
    group_id = uuid.uuid4()
    with use_caller(ADMIN):
        assignment.authorize_rule_scope(
            provider,
            customer="c-1",
            target_group_id=group_id,
            rule_id="rule-1",
            vp_client=vp,
        )
    call = vp.calls[-1]
    assert call["context"]["targetGroup"] == {"string": str(group_id)}
    assert "targetUserId" not in call["context"]
