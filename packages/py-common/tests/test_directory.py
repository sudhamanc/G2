"""Unit tests for ``galaxy_common.directory`` (add-pm-assignment-and-checklists,
task 3.2) and the lifted platform audit helper.

The directory helpers are decision-time mirror reads of the identity tables
(``identity_user`` + ``identity_user_role`` + ``identity_role`` +
``identity_customer_assignment`` + ``identity_program_assignment``). A scripted
``DirectoryExecutor`` (no AWS) seeds the mirror and covers the task's verify
criterion: active/inactive, role held/not-held, covering/non-covering customer,
the supervision read, and the PGM customer union. The audit helper writes a row
identical in shape to the delivered identity-access audit.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes import FakeProvider

from galaxy_common import directory
from galaxy_common.audit import write_audit_entry
from galaxy_common.auth import Caller, use_caller
from galaxy_common.testing import FakeExecutor, FakeResult


class DirectoryExecutor(FakeExecutor):
    """FakeExecutor answering the directory helper's identity-table reads.

    Seeded mirrors: ``users`` (user_id → status), ``role_ids`` (role name →
    role id), ``user_role_pairs`` (the (user_id, role_id) holds),
    ``customer_assignments`` (user_id → customer keys) and
    ``program_assignments`` (program manager → supervised PM ids)."""

    def __init__(
        self,
        *,
        users: dict[str, str] | None = None,
        role_ids: dict[str, str] | None = None,
        user_role_pairs: set[tuple[str, str]] | None = None,
        customer_assignments: dict[str, list[str]] | None = None,
        program_assignments: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__()
        self._users = users or {}
        self._role_ids = role_ids or {}
        self._user_role_pairs = user_role_pairs or set()
        self._customer_assignments = customer_assignments or {}
        self._program_assignments = program_assignments or {}

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        params = tuple(params) if params is not None else ()
        flat = " ".join(sql.split())
        self.executed.append((sql, params))
        if flat.startswith("SELECT status FROM identity_user WHERE user_id = %s"):
            status = self._users.get(str(params[0]))
            return FakeResult([(status,)] if status is not None else [])
        if flat.startswith("SELECT id FROM identity_role WHERE name = %s"):
            role_id = self._role_ids.get(str(params[0]))
            return FakeResult([(role_id,)] if role_id is not None else [])
        if flat.startswith(
            "SELECT role_id FROM identity_user_role WHERE user_id = %s AND role_id = %s"
        ):
            hit = (str(params[0]), str(params[1])) in self._user_role_pairs
            return FakeResult([(params[1],)] if hit else [])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = %s AND customer_key = %s"
        ):
            hit = str(params[1]) in self._customer_assignments.get(str(params[0]), [])
            return FakeResult([(params[1],)] if hit else [])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = ANY(%s)"
        ):
            out: list[str] = []
            for user_id in params[0]:
                out.extend(self._customer_assignments.get(str(user_id), []))
            return FakeResult([(key,) for key in out])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s"
        ):
            keys = self._customer_assignments.get(str(params[0]), [])
            return FakeResult([(key,) for key in keys])
        if flat.startswith(
            "SELECT project_manager_user_id FROM identity_program_assignment "
            "WHERE program_manager_user_id = %s"
        ):
            pms = self._program_assignments.get(str(params[0]), [])
            return FakeResult([(pm,) for pm in pms])
        return FakeResult([])


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(
        DirectoryExecutor(
            users={"pm-1": "active", "pm-2": "active", "offboarded": "disabled"},
            role_ids={"customerProjectManager": "role-pm-id"},
            user_role_pairs={("pm-1", "role-pm-id"), ("pm-2", "role-pm-id")},
            customer_assignments={
                "pm-1": ["c-1", "c-2"],
                "pm-2": ["c-3"],
            },
            program_assignments={"pgm-1": ["pm-1", "pm-2"]},
        )
    )


# --------------------------------------------------------------------------
# is_active_user
# --------------------------------------------------------------------------


def test_is_active_user_true_for_active(provider: FakeProvider) -> None:
    assert directory.is_active_user("pm-1", provider=provider) is True


def test_is_active_user_false_for_disabled(provider: FakeProvider) -> None:
    assert directory.is_active_user("offboarded", provider=provider) is False


def test_is_active_user_false_for_unknown(provider: FakeProvider) -> None:
    # Fail closed: a missing row is never an active user.
    assert directory.is_active_user("ghost", provider=provider) is False


# --------------------------------------------------------------------------
# is_active_project_manager
# --------------------------------------------------------------------------


def test_is_active_project_manager_true(provider: FakeProvider) -> None:
    assert directory.is_active_project_manager("pm-1", provider=provider) is True


def test_is_active_project_manager_false_when_not_held(provider: FakeProvider) -> None:
    # pgm-1 is active but holds no project-manager role.
    assert directory.is_active_project_manager("pgm-1", provider=provider) is False


def test_is_active_project_manager_false_when_inactive(provider: FakeProvider) -> None:
    # offboarded is disabled even though it could hold the role.
    assert directory.is_active_project_manager("offboarded", provider=provider) is False


def test_is_active_project_manager_false_when_role_row_absent() -> None:
    # The PM role row is not seeded → no user can be validated as a PM.
    conn = DirectoryExecutor(users={"pm-1": "active"})
    assert (
        directory.is_active_project_manager("pm-1", provider=FakeProvider(conn))
        is False
    )


# --------------------------------------------------------------------------
# covers_customer (TM-2)
# --------------------------------------------------------------------------


def test_covers_customer_true(provider: FakeProvider) -> None:
    assert directory.covers_customer("pm-1", "c-1", provider=provider) is True


def test_covers_customer_false_for_uncovered(provider: FakeProvider) -> None:
    # pm-1 covers c-1/c-2 but not c-3.
    assert directory.covers_customer("pm-1", "c-3", provider=provider) is False


def test_covers_customer_false_for_unknown_user(provider: FakeProvider) -> None:
    assert directory.covers_customer("ghost", "c-1", provider=provider) is False


# --------------------------------------------------------------------------
# supervised_pm_ids + customers_for_users (ADR-0024 decision 3)
# --------------------------------------------------------------------------


def test_supervised_pm_ids(provider: FakeProvider) -> None:
    assert directory.supervised_pm_ids("pgm-1", provider=provider) == [
        "pm-1",
        "pm-2",
    ]


def test_supervised_pm_ids_empty_for_non_pgm(provider: FakeProvider) -> None:
    assert directory.supervised_pm_ids("pm-1", provider=provider) == []


def test_customers_for_users_union(provider: FakeProvider) -> None:
    # The PGM's per-customer scoping is exactly its supervised PMs' coverage.
    assert sorted(
        directory.customers_for_users(["pm-1", "pm-2"], provider=provider)
    ) == ["c-1", "c-2", "c-3"]


def test_customers_for_users_empty_input_issues_no_query() -> None:
    # The backward-compat guard's zero-extra-query property: an empty input is
    # an empty result with NO query at all.
    conn = DirectoryExecutor()
    assert directory.customers_for_users([], provider=FakeProvider(conn)) == []
    assert conn.executed == []


# --------------------------------------------------------------------------
# assigned_customers + customer_scope (ADR-0024 decision 3 — CR-3 / SEC-03)
# --------------------------------------------------------------------------


def test_assigned_customers_lists_the_users_own_keys(provider: FakeProvider) -> None:
    assert sorted(directory.assigned_customers("pm-1", provider=provider)) == [
        "c-1",
        "c-2",
    ]


def test_customer_scope_for_project_manager_skips_supervision_reads() -> None:
    conn = DirectoryExecutor(
        customer_assignments={"pm-1": ["c-1", "c-2"]},
        program_assignments={"pgm-1": ["pm-1"]},
    )
    scope, supervised = directory.customer_scope(
        "pm-1", ("customerProjectManager",), provider=FakeProvider(conn)
    )
    assert scope == ["c-1", "c-2"]
    assert supervised == []
    assert not any("identity_program_assignment" in sql for sql, _ in conn.executed)


def test_customer_scope_for_program_manager_unions_supervised_pm_customers() -> None:
    conn = DirectoryExecutor(
        customer_assignments={
            "pgm-1": ["c-own", "c-1"],
            "pm-1": ["c-1", "c-2"],
            "pm-2": ["c-3"],
        },
        program_assignments={"pgm-1": ["pm-1", "pm-2"]},
    )
    scope, supervised = directory.customer_scope(
        "pgm-1", ("programManager",), provider=FakeProvider(conn)
    )
    # Own first, supervised union appended, deduplicated in order.
    assert scope == ["c-own", "c-1", "c-2", "c-3"]
    assert supervised == ["pm-1", "pm-2"]


def test_customer_scope_for_program_manager_without_supervision_is_own_only() -> None:
    conn = DirectoryExecutor(customer_assignments={"pgm-1": ["c-own"]})
    scope, supervised = directory.customer_scope(
        "pgm-1", ("programManager",), provider=FakeProvider(conn)
    )
    assert scope == ["c-own"]
    assert supervised == []
    assert not any("ANY" in sql.upper() for sql, _ in conn.executed)


# --------------------------------------------------------------------------
# Lifted platform audit helper (TM-5) — identical shape to the delivered
# identity-access audit.
# --------------------------------------------------------------------------


def test_write_audit_entry_shape_matches_delivered_identity_audit() -> None:
    conn = DirectoryExecutor()
    caller = Caller(kind="user", subject="pgm-1", roles=("programManager",))
    with use_caller(caller):
        write_audit_entry(conn, action="rule.create", target="rule-9")
    inserts = [
        (sql, params)
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(inserts) == 1
    # (actor, actor_kind, action, target, outcome, correlation_id)
    params = inserts[0][1]
    assert params is not None
    assert params[0] == "pgm-1"
    assert params[1] == "user"
    assert params[2] == "rule.create"
    assert params[3] == "rule-9"
    assert params[4] == "success"
    assert isinstance(params[5], str) and params[5]  # correlation id populated


def test_write_audit_entry_explicit_caller_overrides_current() -> None:
    conn = DirectoryExecutor()
    explicit = Caller(kind="client", subject="client-m2m", roles=())
    write_audit_entry(conn, action="template.delete", target="tpl-3", caller=explicit)
    inserts = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(inserts) == 1
    assert inserts[0] is not None
    assert inserts[0][0] == "client-m2m"
    assert inserts[0][1] == "client"
