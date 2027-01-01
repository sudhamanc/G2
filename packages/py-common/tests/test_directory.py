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
    ``customer_assignments`` (user_id → customer keys),
    ``program_assignments`` (program manager → supervised PM ids),
    ``group_memberships`` (user_id → group ids), ``group_customers``
    (group_id → covered customer keys), ``group_admins`` (user_id →
    administered group ids), ``groups`` (group_id → name) and
    ``display_records`` (user_id → (recorded display_name, email))."""

    def __init__(
        self,
        *,
        users: dict[str, str] | None = None,
        role_ids: dict[str, str] | None = None,
        user_role_pairs: set[tuple[str, str]] | None = None,
        customer_assignments: dict[str, list[str]] | None = None,
        program_assignments: dict[str, list[str]] | None = None,
        group_memberships: dict[str, list[str]] | None = None,
        group_customers: dict[str, list[str]] | None = None,
        group_admins: dict[str, list[str]] | None = None,
        groups: dict[str, str] | None = None,
        display_records: dict[str, tuple[str | None, str | None]] | None = None,
    ) -> None:
        super().__init__()
        self._users = users or {}
        self._role_ids = role_ids or {}
        self._user_role_pairs = user_role_pairs or set()
        self._customer_assignments = customer_assignments or {}
        self._program_assignments = program_assignments or {}
        self._group_memberships = group_memberships or {}
        self._group_customers = group_customers or {}
        self._group_admins = group_admins or {}
        self._groups = groups or {}
        self._display_records = display_records or {}

    def _group_covered(self, user_id: str) -> list[str]:
        out: list[str] = []
        for group_id in self._group_memberships.get(user_id, []):
            out.extend(self._group_customers.get(group_id, []))
        return out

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
            "WHERE user_id = %s UNION ALL"
        ):
            user_id = str(params[0])
            keys = [
                *self._customer_assignments.get(user_id, []),
                *self._group_covered(user_id),
            ]
            return FakeResult([(key,) for key in keys])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = ANY(%s) UNION ALL"
        ):
            out: list[str] = []
            for user_id in params[0]:
                out.extend(self._customer_assignments.get(str(user_id), []))
            for user_id in params[1]:
                out.extend(self._group_covered(str(user_id)))
            return FakeResult([(key,) for key in out])
        if flat.startswith(
            "SELECT 1 FROM identity_customer_assignment "
            "WHERE user_id = %s AND customer_key = %s UNION ALL"
        ):
            user_id = str(params[0])
            customer_key = str(params[1])
            if customer_key in self._customer_assignments.get(
                user_id, []
            ) or customer_key in self._group_covered(user_id):
                return FakeResult([(1,)])
            return FakeResult([])
        if flat.startswith(
            "SELECT group_id FROM identity_user_group_admin WHERE user_id = %s"
        ):
            groups = self._group_admins.get(str(params[0]), [])
            return FakeResult([(group_id,) for group_id in groups])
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
            out = []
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
        if flat.startswith(
            "SELECT u.user_id, COALESCE(NULLIF(btrim(u.display_name), ''), "
            "NULLIF(u.email, ''), u.user_id) AS display_name "
            "FROM identity_user u WHERE u.user_id = ANY(%s)"
        ):
            out = []
            for user_id in params[0]:
                record = self._display_records.get(str(user_id))
                if record is None:
                    continue
                recorded, email = record
                label = (
                    (recorded or "").strip() or (email or "").strip() or str(user_id)
                )
                out.append((str(user_id), label))
            return FakeResult(out)
        if flat.startswith(
            "SELECT id, name FROM identity_user_group WHERE id = ANY(%s)"
        ):
            out = [
                (str(gid), self._groups[str(gid)])
                for gid in params[0]
                if str(gid) in self._groups
            ]
            return FakeResult(out)
        if flat.startswith(
            "SELECT m.user_id, g.id, g.name FROM identity_user_group_member m "
            "JOIN identity_user_group g ON g.id = m.group_id "
            "WHERE m.user_id = ANY(%s)"
        ):
            out = []
            for user_id in sorted(str(uid) for uid in params[0]):
                member_of = [
                    (gid, self._groups[gid])
                    for gid in self._group_memberships.get(user_id, [])
                    if gid in self._groups
                ]
                member_of.sort(key=lambda pair: (pair[1].lower(), pair[0]))
                for gid, name in member_of:
                    out.append((user_id, gid, name))
            return FakeResult(out)
        if flat.startswith(
            "SELECT group_id, 'member' FROM identity_user_group_member "
            "WHERE user_id = %s UNION ALL"
        ):
            user_id = str(params[0])
            members = self._group_memberships.get(user_id, [])
            admins = self._group_admins.get(user_id, [])
            rows = [(gid, "member") for gid in members]
            rows.extend((gid, "admin") for gid in admins)
            return FakeResult(rows)
        if flat.startswith(
            "SELECT group_id FROM identity_user_group_member WHERE user_id = %s"
        ):
            groups = self._group_memberships.get(str(params[0]), [])
            return FakeResult([(group_id,) for group_id in groups])
        if flat.startswith("SELECT 1 FROM identity_user_group WHERE id = %s"):
            hit = str(params[0]) in self._groups
            return FakeResult([(1,)] if hit else [])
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
# Effective customer coverage (add-user-groups, task 1.1; design › Shared
# resolution and policy helper). Direct assignments ∪ group-covered customers,
# ONE implementation, no cache, every failure propagates.
# --------------------------------------------------------------------------

#: The design's exact effective-coverage query (whitespace-normalized).
EFFECTIVE_COVERAGE_SQL = (
    "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s "
    "UNION ALL "
    "SELECT c.customer_key FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = %s"
)


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _group_provider() -> FakeProvider:
    """Seeded directory with direct assignments, groups, and group admins."""
    return FakeProvider(
        DirectoryExecutor(
            customer_assignments={
                "pm-1": ["c-1"],
                "pm-2": ["c-a"],
                "pm-3": ["c-own"],
                "pm-4": [],
                "pgm-1": ["c-own"],
            },
            program_assignments={"pgm-1": ["pm-2", "pm-3"]},
            group_memberships={
                "pm-2": ["g-1", "g-2"],
                "pm-4": ["g-1"],
            },
            group_customers={
                "g-1": ["c-a", "c-b"],
                "g-2": ["c-c"],
            },
            group_admins={"pm-1": ["g-1"]},
        )
    )


def test_effective_coverage_query_is_union_all_with_ordered_python_dedupe() -> None:
    # pm-2 is assigned c-a directly and group g-1 also covers c-a and c-b;
    # UNION ALL returns the duplicate row and Python collapses it in order.
    conn = DirectoryExecutor(
        customer_assignments={"pm-2": ["c-a"]},
        group_memberships={"pm-2": ["g-1"]},
        group_customers={"g-1": ["c-a", "c-b"]},
    )
    scope, supervised = directory.customer_scope(
        "pm-2", ("customerProjectManager",), provider=FakeProvider(conn)
    )
    assert scope == ["c-a", "c-b"]
    assert supervised == []
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    flat = _flat(sql)
    assert flat == _flat(EFFECTIVE_COVERAGE_SQL)
    assert flat.count("UNION") == flat.count("UNION ALL")
    assert params == ("pm-2", "pm-2")


def test_customer_scope_for_group_member_unions_two_groups_and_direct() -> None:
    provider = _group_provider()
    scope, supervised = directory.customer_scope(
        "pm-2", ("customerProjectManager",), provider=provider
    )
    assert scope == ["c-a", "c-b", "c-c"]
    assert supervised == []


def test_customer_scope_for_member_without_direct_assignment() -> None:
    provider = _group_provider()
    scope, supervised = directory.customer_scope(
        "pm-4", ("customerProjectManager",), provider=provider
    )
    assert scope == ["c-a", "c-b"]
    assert supervised == []


def test_customer_scope_without_groups_or_pgm_is_one_query_same_set() -> None:
    # Backward-compatibility guard: a caller holding neither group membership
    # nor programManager gets the identical set from one transaction/one query
    # (the union query replaces the delivered single assignment query).
    conn = DirectoryExecutor(customer_assignments={"pm-3": ["c-x"]})
    provider = FakeProvider(conn)
    scope, supervised = directory.customer_scope(
        "pm-3", ("customerProjectManager",), provider=provider
    )
    assert scope == ["c-x"]
    assert supervised == []
    assert len(conn.executed) == 1
    assert provider.connect_count == 1
    assert "UNION ALL" in _flat(conn.executed[0][0])


def test_program_manager_union_includes_supervised_group_covered_customers() -> None:
    provider = _group_provider()
    conn = provider.conn
    scope, supervised = directory.customer_scope(
        "pgm-1", ("programManager",), provider=provider
    )
    # Own c-own first, then the supervised PMs' *effective* coverage (pm-2's
    # group coverage included), deduplicated in order.
    assert scope == ["c-own", "c-a", "c-b", "c-c"]
    assert supervised == ["pm-2", "pm-3"]
    assert len(conn.executed) == 3
    any_calls = [(sql, params) for sql, params in conn.executed if "ANY(%s)" in sql]
    assert len(any_calls) == 1
    union_sql, union_params = any_calls[0]
    assert "UNION ALL" in _flat(union_sql)
    assert _flat(union_sql).count("ANY(%s)") == 2
    assert union_params == (["pm-2", "pm-3"], ["pm-2", "pm-3"])
    assert provider.connect_count == 1


def test_covers_customer_true_for_group_covered_key() -> None:
    conn = DirectoryExecutor(
        group_memberships={"pm-2": ["g-1"]},
        group_customers={"g-1": ["c-b"]},
    )
    assert directory.covers_customer("pm-2", "c-b", provider=FakeProvider(conn)) is True
    sql, params = conn.executed[0]
    flat = _flat(sql)
    assert "UNION ALL" in flat
    assert flat.endswith("LIMIT 1")
    assert params == ("pm-2", "c-b", "pm-2", "c-b")


def test_covers_customer_false_for_group_admin_who_is_not_a_member() -> None:
    # Being a group admin alone never grants coverage (ADR-0051).
    conn = DirectoryExecutor(
        group_admins={"pm-1": ["g-1"]},
        group_customers={"g-1": ["c-b"]},
    )
    assert (
        directory.covers_customer("pm-1", "c-b", provider=FakeProvider(conn)) is False
    )


def test_covers_customer_ignores_groups_the_user_does_not_belong_to() -> None:
    conn = DirectoryExecutor(
        group_memberships={"pm-2": ["g-1"]},
        group_customers={"g-1": ["c-b"], "g-2": ["c-c"]},
    )
    provider = FakeProvider(conn)
    assert directory.covers_customer("pm-2", "c-c", provider=provider) is False
    assert directory.covers_customer("pm-2", "c-b", provider=provider) is True


def test_customers_for_users_unions_effective_coverage_and_dedupes() -> None:
    conn = DirectoryExecutor(
        customer_assignments={"pm-1": ["c-1"], "pm-2": ["c-1"]},
        group_memberships={"pm-2": ["g-1"]},
        group_customers={"g-1": ["c-2", "c-1"]},
    )
    result = directory.customers_for_users(
        ["pm-1", "pm-2"], provider=FakeProvider(conn)
    )
    assert result == ["c-1", "c-2"]
    sql, params = conn.executed[0]
    flat = _flat(sql)
    assert "UNION ALL" in flat
    assert flat.count("ANY(%s)") == 2
    assert params == (["pm-1", "pm-2"], ["pm-1", "pm-2"])


def test_administered_group_ids_returns_callers_group_ids() -> None:
    conn = DirectoryExecutor(group_admins={"pm-1": ["g-1", "g-2"]})
    provider = FakeProvider(conn)
    assert directory.administered_group_ids("pm-1", provider=provider) == ["g-1", "g-2"]
    assert directory.administered_group_ids("ghost", provider=provider) == []
    sql, params = conn.executed[0]
    assert _flat(sql) == (
        "SELECT group_id FROM identity_user_group_admin WHERE user_id = %s"
    )
    assert params == ("pm-1",)


def test_resolve_scope_non_pgm_is_one_query_and_frozen() -> None:
    conn = DirectoryExecutor(customer_assignments={"pm-3": ["c-x"]})
    provider = FakeProvider(conn)
    scope = directory.resolve_scope(
        "pm-3", ("customerProjectManager",), provider=provider
    )
    assert isinstance(scope, directory.DirectoryScope)
    assert scope.assigned_customers == ["c-x"]
    assert scope.supervised_pm_ids == []
    assert scope.administered_groups == []
    assert len(conn.executed) == 1
    assert provider.connect_count == 1
    with pytest.raises(AttributeError):
        scope.assigned_customers = []  # frozen dataclass refuses assignment


def test_resolve_scope_include_administered_groups_adds_one_read() -> None:
    conn = DirectoryExecutor(
        group_memberships={"pm-2": ["g-1"]},
        group_customers={"g-1": ["c-b"]},
        group_admins={"pm-2": ["g-1"]},
    )
    provider = FakeProvider(conn)
    without = directory.resolve_scope(
        "pm-2", ("customerProjectManager",), provider=provider
    )
    assert without.administered_groups == []
    assert len(conn.executed) == 1
    with_admin = directory.resolve_scope(
        "pm-2",
        ("customerProjectManager",),
        include_administered_groups=True,
        provider=provider,
    )
    assert with_admin.assigned_customers == ["c-b"]
    assert with_admin.administered_groups == ["g-1"]
    # First call ran 1 query (no administered read); the second added 2.
    assert len(conn.executed) == 3
    assert provider.connect_count == 2


def test_resolve_scope_program_manager_with_administered_groups_is_one_transaction() -> (
    None
):
    provider = _group_provider()
    conn = provider.conn
    scope = directory.resolve_scope(
        "pgm-1",
        ("programManager",),
        include_administered_groups=True,
        provider=provider,
    )
    assert scope.assigned_customers == ["c-own", "c-a", "c-b", "c-c"]
    assert scope.supervised_pm_ids == ["pm-2", "pm-3"]
    assert scope.administered_groups == []
    assert len(conn.executed) == 4
    assert provider.connect_count == 1


class FailingExecutor(FakeExecutor):
    def execute(self, sql: str, params: Any = None) -> FakeResult:
        raise RuntimeError("dsql unavailable")


def test_directory_failure_propagates_for_every_helper() -> None:
    # Fail closed: no helper swallows a directory failure.
    provider = FakeProvider(FailingExecutor())
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.resolve_scope("pm-1", ("customerProjectManager",), provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.customer_scope("pm-1", ("customerProjectManager",), provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.covers_customer("pm-1", "c-1", provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.customers_for_users(["pm-1"], provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.administered_group_ids("pm-1", provider=provider)


# --------------------------------------------------------------------------
# Directory helper API (assign-projects-through-user-groups, task 1.1;
# design › Shared helper API; ADR-0055). Additive; delivered helpers above.
# --------------------------------------------------------------------------

#: The design's exact shared display-name expression (alias ``u``).
DISPLAY_NAME_SQL = (
    "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
)
SELECT_DISPLAY_NAMES_SQL = (
    "SELECT u.user_id, " + DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE u.user_id = ANY(%s)"
)
SELECT_GROUP_NAMES_SQL = "SELECT id, name FROM identity_user_group WHERE id = ANY(%s)"
SELECT_GROUP_NAMES_FOR_USERS_SQL = (
    "SELECT m.user_id, g.id, g.name FROM identity_user_group_member m "
    "JOIN identity_user_group g ON g.id = m.group_id "
    "WHERE m.user_id = ANY(%s) "
    "ORDER BY m.user_id, g.name_normalized ASC, g.id ASC"
)
SELECT_MEMBER_GROUP_IDS_SQL = (
    "SELECT group_id FROM identity_user_group_member WHERE user_id = %s"
)
SELECT_GROUP_AUTHORITY_SCOPE_SQL = (
    "SELECT group_id, 'member' FROM identity_user_group_member "
    "WHERE user_id = %s "
    "UNION ALL "
    "SELECT group_id, 'admin' FROM identity_user_group_admin WHERE user_id = %s"
)
SELECT_GROUP_EXISTS_SQL = "SELECT 1 FROM identity_user_group WHERE id = %s"


def test_escape_like_escapes_backslash_percent_and_underscore() -> None:
    # ADV-2: the one shared LIKE escaping rule; metacharacters become literal
    # so a search term is always a bound parameter, never a pattern.
    assert directory.escape_like("%_\\") == "\\%\\_\\\\"
    assert directory.escape_like("plain") == "plain"
    assert directory.escape_like("a\\b%c_d") == "a\\\\b\\%c\\_d"


def test_display_name_precedence_recorded_then_email_then_identifier() -> None:
    # Trimmed non-blank recorded name → trimmed non-blank email → identifier.
    assert directory.display_name("  ", " ", "sub-x") == "sub-x"
    assert directory.display_name(" Ann ", "a@x", "s") == "Ann"
    assert directory.display_name(None, " ann@x ", "s") == "ann@x"
    assert directory.display_name(None, None, "pm-noemail") == "pm-noemail"
    # A blank recorded name with no email never fabricates an email.
    assert directory.display_name("   ", None, "sub-y") == "sub-y"


def test_display_name_sql_constant_is_the_single_expression() -> None:
    # The SQL and the Python mirror resolve the same precedence (D7).
    assert (
        directory.DISPLAY_NAME_SQL
        == "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
    )


def test_member_group_ids_returns_ids_in_query_order() -> None:
    conn = DirectoryExecutor(group_memberships={"pm-2": ["g-2", "g-1"]})
    provider = FakeProvider(conn)
    assert directory.member_group_ids("pm-2", provider=provider) == ["g-2", "g-1"]
    assert directory.member_group_ids("ghost", provider=provider) == []
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_MEMBER_GROUP_IDS_SQL
    assert params == ("pm-2",)
    assert provider.connect_count == 2


def test_target_user_group_ids_is_the_same_query_and_constant() -> None:
    # Documented alias over the one member-group query — no second SQL text.
    conn = DirectoryExecutor(group_memberships={"target-1": ["g-1", "g-2"]})
    provider = FakeProvider(conn)
    assert directory.target_user_group_ids("target-1", provider=provider) == [
        "g-1",
        "g-2",
    ]
    assert directory.member_group_ids("target-1", provider=provider) == [
        "g-1",
        "g-2",
    ]
    assert len(conn.executed) == 2
    for sql, params in conn.executed:
        assert _flat(sql) == SELECT_MEMBER_GROUP_IDS_SQL
        assert params == ("target-1",)


def test_group_authority_scope_is_one_union_all_query() -> None:
    conn = DirectoryExecutor(
        group_memberships={"pm-2": ["g-1", "g-2"]},
        group_admins={"pm-2": ["g-9"]},
    )
    provider = FakeProvider(conn)
    members, admins = directory.group_authority_scope("pm-2", provider=provider)
    assert members == ["g-1", "g-2"]
    assert admins == ["g-9"]
    assert len(conn.executed) == 1
    assert provider.connect_count == 1
    sql, params = conn.executed[0]
    flat = _flat(sql)
    assert flat == SELECT_GROUP_AUTHORITY_SCOPE_SQL
    assert flat.count("UNION") == flat.count("UNION ALL")
    assert "'member'" in flat and "'admin'" in flat
    assert params == ("pm-2", "pm-2")


def test_group_authority_scope_admin_ids_without_membership() -> None:
    # A group admin who is not a member: members empty, admins carries the id.
    conn = DirectoryExecutor(group_admins={"pm-1": ["g-1"]})
    members, admins = directory.group_authority_scope(
        "pm-1", provider=FakeProvider(conn)
    )
    assert members == []
    assert admins == ["g-1"]


def test_group_exists_true_and_false() -> None:
    conn = DirectoryExecutor(groups={"g-1": "Connectivity PMs"})
    provider = FakeProvider(conn)
    assert directory.group_exists("g-1", provider=provider) is True
    assert directory.group_exists("ghost", provider=provider) is False
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_GROUP_EXISTS_SQL
    assert params == ("g-1",)
    # One connect per call: each runs in its own read transaction.
    assert provider.connect_count == 2


def test_group_exists_in_runs_on_the_given_open_connection() -> None:
    conn = DirectoryExecutor(groups={"g-1": "Connectivity PMs"})
    assert directory.group_exists_in(conn, "g-1") is True
    assert directory.group_exists_in(conn, "ghost") is False
    assert len(conn.executed) == 2
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_GROUP_EXISTS_SQL
    assert params == ("g-1",)
    # No transaction of its own: it runs on the caller's open connection.
    assert conn.committed == []


def test_group_names_returns_mapping_and_omits_missing_groups() -> None:
    conn = DirectoryExecutor(groups={"g-1": "Connectivity PMs", "g-2": "Ops"})
    provider = FakeProvider(conn)
    assert directory.group_names(["g-1", "g-2", "ghost"], provider=provider) == {
        "g-1": "Connectivity PMs",
        "g-2": "Ops",
    }
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_GROUP_NAMES_SQL
    assert params == (["g-1", "g-2", "ghost"],)


def test_display_names_returns_mapping_with_display_name_precedence() -> None:
    conn = DirectoryExecutor(
        display_records={
            "pm-1": (" Ann ", "ann@x"),
            "pm-2": (None, " pm2@x "),
            "pm-3": ("  ", None),
        }
    )
    provider = FakeProvider(conn)
    assert directory.display_names(
        ["pm-1", "pm-2", "pm-3", "ghost"], provider=provider
    ) == {
        "pm-1": "Ann",
        "pm-2": "pm2@x",
        "pm-3": "pm-3",
    }
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_DISPLAY_NAMES_SQL
    assert params == (["pm-1", "pm-2", "pm-3", "ghost"],)


def test_group_names_for_users_returns_pairs_per_user_ordered_by_name() -> None:
    conn = DirectoryExecutor(
        groups={"g-1": "Connectivity PMs", "g-2": "Ops", "g-3": "Alpha"},
        group_memberships={
            "pm-2": ["g-2", "g-1", "g-3"],
            "pm-4": ["g-1"],
            "pm-5": ["g-missing"],
        },
    )
    provider = FakeProvider(conn)
    assert directory.group_names_for_users(
        ["pm-2", "pm-4", "pm-5"], provider=provider
    ) == {
        "pm-2": [
            ("g-3", "Alpha"),
            ("g-1", "Connectivity PMs"),
            ("g-2", "Ops"),
        ],
        "pm-4": [("g-1", "Connectivity PMs")],
    }
    sql, params = conn.executed[0]
    assert _flat(sql) == SELECT_GROUP_NAMES_FOR_USERS_SQL
    assert params == (["pm-2", "pm-4", "pm-5"],)


def test_empty_input_batched_reads_issue_zero_queries() -> None:
    conn = DirectoryExecutor(groups={"g-1": "Connectivity PMs"})
    provider = FakeProvider(conn)
    assert directory.display_names([], provider=provider) == {}
    assert directory.group_names([], provider=provider) == {}
    assert directory.group_names_for_users([], provider=provider) == {}
    assert conn.executed == []
    assert provider.connect_count == 0


def test_new_directory_helpers_propagate_executor_errors() -> None:
    # Fail closed: no helper swallows a directory failure.
    provider = FakeProvider(FailingExecutor())
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.member_group_ids("pm-1", provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.target_user_group_ids("pm-1", provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.group_authority_scope("pm-1", provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.group_exists("g-1", provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.group_names(["g-1"], provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.display_names(["pm-1"], provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.group_names_for_users(["pm-1"], provider=provider)
    with pytest.raises(RuntimeError, match="dsql unavailable"):
        directory.group_exists_in(FailingExecutor(), "g-1")


def test_new_directory_names_are_exported_in_all() -> None:
    expected = {
        "DISPLAY_NAME_SQL",
        "display_name",
        "member_group_ids",
        "target_user_group_ids",
        "group_authority_scope",
        "group_exists",
        "group_exists_in",
        "group_names",
        "display_names",
        "group_names_for_users",
        "escape_like",
    }
    assert expected <= set(directory.__all__)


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
