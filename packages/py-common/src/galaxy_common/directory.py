"""Decision-time identity directory helpers (add-pm-assignment-and-checklists,
design › Handlers › Directory helper; ADR-0024).

The PM workspace validates assignment targets, rule targets and supervision
sides against the **identity-access directory mirror** — ``identity_user`` +
``identity_user_role`` + ``identity_role`` + ``identity_customer_assignment`` +
``identity_program_assignment`` — read at decision time through the shared
DSQL connection. This is the same sanctioned shared-DSQL pattern the policy
helper already uses (it reads ``identity_customer_assignment`` and writes
``identity_audit_entry`` from every component); a read-forward API call would
add a network hop, an audience wiring and a 503 dependency to every validation
check, and would fail the rule path closed on an identity outage the mirror
already absorbs at decision time (HLD question 6 — mirror chosen over
read-forward).

Every helper is a small, read-only, parameterized query (``%s``-bound only —
AGENTS.md §8.4) run through :func:`galaxy_common.db.transaction`. They are
**fail-closed by construction**: a lookup that finds nothing returns False / an
empty list, never a guess. The caller decides the failure direction — a manual
command fails closed (503, never assigns unvalidated) and the rule path fails
safe to unassigned (D3) — so these helpers never raise on a missing row.

**Effective customer coverage** (add-user-groups, design › Shared resolution
and policy helper, ADR-0051) has one implementation here: the user's direct
``identity_customer_assignment`` rows ∪ the customers covered by every user
group the user is a member of (``identity_user_group_member`` ⋈
``identity_user_group_customer``), resolved at decision time with no cache.
A ``programManager`` additionally unions the effective coverage of its
supervised PMs. Coverage queries use ``UNION ALL`` only (Aurora DSQL) and
deduplicate in Python preserving order (``dict.fromkeys``). A directory
failure is never swallowed — it propagates so the caller fails closed.

**Display names and group reads** (assign-projects-through-user-groups,
design › D7, Shared helper API, ADR-0053) have one shared resolution here:
the SQL expression :data:`DISPLAY_NAME_SQL` and its Python mirror
:func:`display_name` (trimmed recorded name → trimmed email → identifier),
the group membership and authority reads (:func:`member_group_ids`,
:func:`target_user_group_ids`, :func:`group_authority_scope`), group
existence (:func:`group_exists`, :func:`group_exists_in`), the batched
:func:`group_names`, :func:`display_names` and
:func:`group_names_for_users` reads and the one shared ``LIKE`` escaping
helper :func:`escape_like`.

No secrets, no PII beyond user ids (Cognito subs), customer keys and the
display labels the authorised surfaces report.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from galaxy_common.db import ConnectionProvider, Executor, _rows_of, transaction

__all__ = [
    "DISPLAY_NAME_SQL",
    "PROGRAM_MANAGER_ROLE",
    "DirectoryScope",
    "administered_group_ids",
    "assigned_customers",
    "covers_customer",
    "customer_scope",
    "customers_for_users",
    "display_name",
    "display_names",
    "escape_like",
    "group_authority_scope",
    "group_exists",
    "group_exists_in",
    "group_names",
    "group_names_for_users",
    "is_active_project_manager",
    "is_active_user",
    "member_group_ids",
    "resolve_scope",
    "supervised_pm_ids",
    "target_user_group_ids",
]

#: The project-manager role name (the Cognito group, 1:1 with the TMF672
#: ``identity_role`` row — infra/lib/identity-stack.ts ``PmGroup``). The
#: directory helper checks this name when validating a project-manager target.
PROGRAM_MANAGER_ROLE = "customerProjectManager"

#: The program-manager oversight role name (the Cognito group, 1:1 with the
#: TMF672 ``identity_role`` row; ADR-0024). Distinct from the project-manager
#: role above: a program manager's customer scope is the union of the
#: customers of the PMs it supervises.
_PROGRAM_MANAGER_ROLE = "programManager"

_SELECT_USER_STATUS = "SELECT status FROM identity_user WHERE user_id = %s"
_SELECT_ROLE_ID_BY_NAME = "SELECT id FROM identity_role WHERE name = %s"
_SELECT_USER_ROLE = (
    "SELECT role_id FROM identity_user_role WHERE user_id = %s AND role_id = %s"
)
_SELECT_CUSTOMERS_FOR_USER = (
    "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s"
)
#: Effective coverage = direct assignments ∪ group-covered customers. DSQL
#: supports only UNION ALL, so duplicates are collapsed in Python preserving
#: order (dict.fromkeys).
_EFFECTIVE_COVERAGE_QUERY = (
    "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s "
    "UNION ALL "
    "SELECT c.customer_key FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = %s"
)
_EFFECTIVE_COVERAGE_FOR_USERS_QUERY = (
    "SELECT customer_key FROM identity_customer_assignment WHERE user_id = ANY(%s) "
    "UNION ALL "
    "SELECT c.customer_key FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = ANY(%s)"
)
_SELECT_CUSTOMER_COVERAGE = (
    "SELECT 1 FROM identity_customer_assignment "
    "WHERE user_id = %s AND customer_key = %s "
    "UNION ALL "
    "SELECT 1 FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = %s AND c.customer_key = %s "
    "LIMIT 1"
)
_SELECT_SUPERVISED_PMS = (
    "SELECT project_manager_user_id FROM identity_program_assignment "
    "WHERE program_manager_user_id = %s"
)
_SELECT_ADMINISTERED_GROUPS = (
    "SELECT group_id FROM identity_user_group_admin WHERE user_id = %s"
)

#: The single shared display-name SQL expression
#: (assign-projects-through-user-groups, design › D7, Shared helper API).
#: **Alias convention: the ``identity_user`` row is aliased ``u``** in every
#: query that embeds this constant. Precedence: trimmed non-blank recorded
#: name, else trimmed non-blank email, else the user identifier — never a
#: fabricated email.
DISPLAY_NAME_SQL = (
    "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
)
_SELECT_MEMBER_GROUP_IDS = (
    "SELECT group_id FROM identity_user_group_member WHERE user_id = %s"
)
#: Group authority scope in one ``UNION ALL`` query (Aurora DSQL supports no
#: plain ``UNION``): a literal kind discriminator splits member and admin rows.
_SELECT_GROUP_AUTHORITY_SCOPE = (
    "SELECT group_id, 'member' FROM identity_user_group_member "
    "WHERE user_id = %s "
    "UNION ALL "
    "SELECT group_id, 'admin' FROM identity_user_group_admin WHERE user_id = %s"
)
_SELECT_GROUP_EXISTS = "SELECT 1 FROM identity_user_group WHERE id = %s"
_SELECT_GROUP_NAMES = "SELECT id, name FROM identity_user_group WHERE id = ANY(%s)"
_SELECT_DISPLAY_NAMES = (
    "SELECT u.user_id, " + DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE u.user_id = ANY(%s)"
)
_SELECT_GROUP_NAMES_FOR_USERS = (
    "SELECT m.user_id, g.id, g.name FROM identity_user_group_member m "
    "JOIN identity_user_group g ON g.id = m.group_id "
    "WHERE m.user_id = ANY(%s) "
    "ORDER BY m.user_id, g.name_normalized ASC, g.id ASC"
)


@dataclass(frozen=True)
class DirectoryScope:
    """One decision-time resolution of a user's directory scope.

    ``assigned_customers`` is the user's **effective** customer coverage
    (direct assignments ∪ group-covered customers, plus for a ``programManager``
    the effective coverage of its supervised PMs).
    ``administered_groups`` holds the caller's group-admin designations only
    when :func:`resolve_scope` is asked for them (opt-in, ADR-0051).
    """

    assigned_customers: list[str]
    supervised_pm_ids: list[str]
    administered_groups: list[str]


def is_active_user(user_id: str, provider: ConnectionProvider | None = None) -> bool:
    """True when ``identity_user`` carries the user with ``status='active'``.

    A missing row or any non-active status is False (fail closed — the target
    cannot be validated as active)."""

    def work(conn: Executor) -> bool:
        rows = _rows_of(conn.execute(_SELECT_USER_STATUS, (user_id,)))
        return bool(rows) and str(rows[0][0]) == "active"

    return transaction(work, provider=provider)


def is_active_project_manager(
    user_id: str, provider: ConnectionProvider | None = None
) -> bool:
    """True when the user is an **active** holder of the project-manager role.

    Two directory reads in one small transaction: the user's active status and
    the role hold (``identity_user_role`` → ``identity_role`` by the
    :data:`PROGRAM_MANAGER_ROLE` name). A deactivated user or a user without
    the role is False (the assignment target validation rejects with 400
    ``InvalidTarget``)."""

    def work(conn: Executor) -> bool:
        status_rows = _rows_of(conn.execute(_SELECT_USER_STATUS, (user_id,)))
        if not status_rows or str(status_rows[0][0]) != "active":
            return False
        role_rows = _rows_of(
            conn.execute(_SELECT_ROLE_ID_BY_NAME, (PROGRAM_MANAGER_ROLE,))
        )
        if not role_rows:
            return False
        role_id = role_rows[0][0]
        hold_rows = _rows_of(conn.execute(_SELECT_USER_ROLE, (user_id, role_id)))
        return bool(hold_rows)

    return transaction(work, provider=provider)


def covers_customer(
    user_id: str, customer_external_id: str, provider: ConnectionProvider | None = None
) -> bool:
    """True when the user's **effective** coverage (direct assignments ∪
    customers covered by the user groups the user is a member of) includes
    ``customer_external_id`` (TM-2 — ownership must never outrun the customer
    scope). A missing assignment is False (the target is rejected with 400
    ``InvalidTarget``; the rule path fails safe to unassigned).

    No supervision union: a claim/assign target is an active project manager,
    whose own coverage is direct ∪ group. Being a group admin alone grants no
    coverage (ADR-0051)."""

    def work(conn: Executor) -> bool:
        rows = _rows_of(
            conn.execute(
                _SELECT_CUSTOMER_COVERAGE,
                (user_id, customer_external_id, user_id, customer_external_id),
            )
        )
        return bool(rows)

    return transaction(work, provider=provider)


def assigned_customers(
    user_id: str, provider: ConnectionProvider | None = None
) -> list[str]:
    """The user's **own** ``identity_customer_assignment`` customer keys
    (``WHERE user_id = %s``). Use :func:`customer_scope` for the full
    decision-time effective scope of a principal (group-covered customers and
    the programManager supervised union)."""

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_CUSTOMERS_FOR_USER, (user_id,)))
        return [str(row[0]) for row in rows]

    return transaction(work, provider=provider)


def resolve_scope(
    user_id: str,
    roles: Sequence[str],
    *,
    include_administered_groups: bool = False,
    provider: ConnectionProvider | None = None,
) -> DirectoryScope:
    """The single combined decision-time scope read for a user principal.

    All reads run in **one** transaction/connection:

    - the user's effective coverage (direct assignments ∪ group-covered
      customers, ``UNION ALL``, deduplicated in Python preserving order);
    - only for a ``programManager``: the supervised PM ids and the effective
      coverage of those PMs unioned into ``assigned_customers``;
    - only when ``include_administered_groups`` is true: the caller's
      administered group ids (opt-in group authority, ADR-0051). With the
      default ``False`` this adds **zero** queries.

    No cache and no exception swallowing: a directory failure propagates so
    the caller fails closed (503)."""
    is_program_manager = _PROGRAM_MANAGER_ROLE in set(roles)

    def work(conn: Executor) -> DirectoryScope:
        # UNION ALL returns duplicates; collapse in Python preserving order.
        own = list(
            dict.fromkeys(
                str(row[0])
                for row in _rows_of(
                    conn.execute(_EFFECTIVE_COVERAGE_QUERY, (user_id, user_id))
                )
            )
        )
        supervised: list[str] = []
        assigned_customers = own
        if is_program_manager:
            supervised = [
                str(row[0])
                for row in _rows_of(conn.execute(_SELECT_SUPERVISED_PMS, (user_id,)))
            ]
            if supervised:
                ids = list(supervised)
                supervised_rows = _rows_of(
                    conn.execute(_EFFECTIVE_COVERAGE_FOR_USERS_QUERY, (ids, ids))
                )
                union = [*own, *(str(row[0]) for row in supervised_rows)]
                assigned_customers = list(dict.fromkeys(union))
        administered_groups: list[str] = []
        if include_administered_groups:
            administered_groups = [
                str(row[0])
                for row in _rows_of(
                    conn.execute(_SELECT_ADMINISTERED_GROUPS, (user_id,))
                )
            ]
        return DirectoryScope(
            assigned_customers=assigned_customers,
            supervised_pm_ids=supervised,
            administered_groups=administered_groups,
        )

    return transaction(work, provider=provider)


def customer_scope(
    user_id: str,
    roles: Sequence[str],
    provider: ConnectionProvider | None = None,
) -> tuple[list[str], list[str]]:
    """The decision-time ``(assigned_customers, supervised_pm_ids)`` scope for
    a user principal (ADR-0024 decision 3; add-user-groups effective coverage).

    ``assigned_customers`` is the user's **effective** coverage: direct
    ``identity_customer_assignment`` rows ∪ customers covered by the user
    groups the user is a member of, deduplicated in order. A
    ``programManager`` additionally unions the effective coverage of the PMs it
    supervises and gets the supervised PM ids.

    Non-``programManager`` callers run **one** query and an empty supervision
    list with **zero extra queries** (the backward-compatibility guard — the
    union query replaces the delivered single assignment query). A
    ``programManager`` with supervision runs three queries; all reads run in
    **one** transaction/connection. No cache: a membership or covered-customer
    change is visible on the next request. :func:`galaxy_common.policy.authorize`
    and the customer-scoped collection row filters both use this one
    resolution — no second implementation."""
    scope = resolve_scope(user_id, roles, provider=provider)
    return scope.assigned_customers, scope.supervised_pm_ids


def administered_group_ids(
    user_id: str, provider: ConnectionProvider | None = None
) -> list[str]:
    """The user group ids the user administers (``identity_user_group_admin``
    rows where the user is the administrator; ADR-0051). Opt-in group-authority
    read used by the identity-access group handlers; a user with no admin row
    gets an empty list. Every failure propagates so the caller fails closed."""

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_ADMINISTERED_GROUPS, (user_id,)))
        return [str(row[0]) for row in rows]

    return transaction(work, provider=provider)


def customers_for_users(
    user_ids: list[str], provider: ConnectionProvider | None = None
) -> list[str]:
    """The union of the **effective** customer coverage (direct assignments ∪
    group-covered customers) of a set of users (the PGM ``assignedCustomers``
    union — ADR-0024 decision 3). One parameterized read
    (``user_id = ANY(%s)`` twice, ``UNION ALL``), deduplicated in Python
    preserving order. An empty input is an empty result with **no query** (the
    backward-compat guard's zero-extra-query property for the no-supervision
    case)."""
    if not user_ids:
        return []

    def work(conn: Executor) -> list[str]:
        ids = list(user_ids)
        rows = _rows_of(conn.execute(_EFFECTIVE_COVERAGE_FOR_USERS_QUERY, (ids, ids)))
        return list(dict.fromkeys(str(row[0]) for row in rows))

    return transaction(work, provider=provider)


def supervised_pm_ids(
    user_id: str, provider: ConnectionProvider | None = None
) -> list[str]:
    """The project managers a program manager oversees (the
    ``identity_program_assignment`` rows where the caller is the program
    manager). The shared decision-time resolution: the policy helper builds the
    ``supervisedPMs`` context key and the ``assignedCustomers`` union from it,
    and the project-management scoping queries (overdue / oversight / queue)
    reuse the same read — one resolution, no second implementation (design ›
    Handlers › Py-common). An empty list means no supervision (the PGM has no
    oversight scope)."""

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_SUPERVISED_PMS, (user_id,)))
        return [str(row[0]) for row in rows]

    return transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Group membership, group existence, display names and LIKE escaping
# (assign-projects-through-user-groups, task 1.1; design › Shared helper API,
# D7; ADR-0053). Additive: every helper is a small parameterized read in its
# own transaction; a missing row is omitted (the caller falls back to the
# identifier); an infrastructure error propagates so the caller fails closed.
# --------------------------------------------------------------------------


def display_name(recorded: str | None, email: str | None, user_id: str) -> str:
    """The Python mirror of :data:`DISPLAY_NAME_SQL` (design › D7).

    Trimmed non-blank recorded name, else trimmed non-blank email, else the
    user identifier. A user with neither name nor email gets its identifier
    as the label — no email is ever fabricated."""
    name = (recorded or "").strip()
    if name:
        return name
    mail = (email or "").strip()
    if mail:
        return mail
    return user_id


def escape_like(value: str) -> str:
    """Escape the LIKE metacharacters ``\\``, ``%`` and ``_`` (ADV-2).

    The one shared escaping rule: a search term is never interpolated into
    SQL — the caller binds ``%{escape_like(search)}%`` as a parameter to a
    constant ``ILIKE %s ESCAPE '\\'`` predicate so every wildcard in the term
    matches literally. ``identity-access``'s user search imports this helper
    instead of keeping a local copy."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def member_group_ids(
    user_id: str, provider: ConnectionProvider | None = None
) -> list[str]:
    """The user group ids the user is a member of
    (``identity_user_group_member`` rows, in query order). One read in its
    own transaction; the claim path resolves it once per request and reuses
    the list for the Cedar ``memberGroups`` set and the SQL ``ANY(%s)`` bind.
    A user with no membership gets an empty list; every failure propagates."""

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_MEMBER_GROUP_IDS, (user_id,)))
        return [str(row[0]) for row in rows]

    return transaction(work, provider=provider)


def target_user_group_ids(
    user_id: str, provider: ConnectionProvider | None = None
) -> list[str]:
    """The user group ids a **target** user belongs to — a documented alias
    over the one member-group query so no second SQL implementation exists
    (used for the Cedar ``targetUserGroups`` context set)."""
    return member_group_ids(user_id, provider=provider)


def group_authority_scope(
    user_id: str, provider: ConnectionProvider | None = None
) -> tuple[list[str], list[str]]:
    """The user's group authority in one ``UNION ALL`` read:
    ``(member_ids, admin_ids)``.

    The SQL carries a literal kind discriminator (``'member'`` / ``'admin'``)
    so both scopes come from one query; ids keep query order. Being an admin
    alone grants no membership and no customer coverage (ADR-0051). A user
    with neither gets two empty lists; every failure propagates."""

    def work(conn: Executor) -> tuple[list[str], list[str]]:
        rows = _rows_of(conn.execute(_SELECT_GROUP_AUTHORITY_SCOPE, (user_id, user_id)))
        members: list[str] = []
        admins: list[str] = []
        for row in rows:
            group_id = str(row[0])
            kind = str(row[1])
            if kind == "member":
                members.append(group_id)
            elif kind == "admin":
                admins.append(group_id)
        return members, admins

    return transaction(work, provider=provider)


def group_exists_in(conn: Executor, group_id: str) -> bool:
    """True when ``identity_user_group`` carries the group, read on the
    **caller's open connection** (the in-transaction re-check of a group
    target; ``SELECT 1 FROM identity_user_group WHERE id = %s``). No
    transaction of its own and no exception swallowing."""
    rows = _rows_of(conn.execute(_SELECT_GROUP_EXISTS, (group_id,)))
    return bool(rows)


def group_exists(group_id: str, provider: ConnectionProvider | None = None) -> bool:
    """True when ``identity_user_group`` carries the group (the
    pre-transaction existence check of a group target or assignment rule).
    One read in its own transaction; a missing group is False (the caller
    refuses with 400 ``InvalidTarget`` or skips the rule)."""

    def work(conn: Executor) -> bool:
        return group_exists_in(conn, group_id)

    return transaction(work, provider=provider)


def group_names(
    group_ids: Sequence[str], provider: ConnectionProvider | None = None
) -> dict[str, str]:
    """The ``{group_id: name}`` mapping for a batch of group ids
    (``SELECT id, name FROM identity_user_group WHERE id = ANY(%s)``).

    One query for the whole batch; an empty input is ``{}`` with **no
    query**; a missing group row is omitted so the caller falls back to the
    identifier as the label. Every failure propagates."""
    if not group_ids:
        return {}

    def work(conn: Executor) -> dict[str, str]:
        ids = list(group_ids)
        rows = _rows_of(conn.execute(_SELECT_GROUP_NAMES, (ids,)))
        return {str(row[0]): str(row[1]) for row in rows}

    return transaction(work, provider=provider)


def display_names(
    user_ids: Sequence[str], provider: ConnectionProvider | None = None
) -> dict[str, str]:
    """The ``{user_id: display_name}`` mapping for a batch of user ids.

    One query for the whole page (``u.user_id = ANY(%s)``) using the single
    shared :data:`DISPLAY_NAME_SQL` expression; an empty input is ``{}`` with
    **no query**; a missing directory row is omitted so the caller falls back
    to the identifier. Every failure propagates (mapped to 503)."""
    if not user_ids:
        return {}

    def work(conn: Executor) -> dict[str, str]:
        ids = list(user_ids)
        rows = _rows_of(conn.execute(_SELECT_DISPLAY_NAMES, (ids,)))
        return {str(row[0]): str(row[1]) for row in rows}

    return transaction(work, provider=provider)


def group_names_for_users(
    user_ids: Sequence[str], provider: ConnectionProvider | None = None
) -> dict[str, list[tuple[str, str]]]:
    """The ``{user_id: [(group_id, group_name), …]}`` mapping for a batch of
    user ids — the eligible-target page's batched group-name read.

    One query (``identity_user_group_member`` ⋈ ``identity_user_group``,
    ``m.user_id = ANY(%s)``, ordered by user, group name and id); an empty
    input is ``{}`` with **no query**; a user with no groups is omitted. Each
    user's pairs are ordered by group name (``name_normalized``) then id.
    Every failure propagates."""
    if not user_ids:
        return {}

    def work(conn: Executor) -> dict[str, list[tuple[str, str]]]:
        ids = list(user_ids)
        rows = _rows_of(conn.execute(_SELECT_GROUP_NAMES_FOR_USERS, (ids,)))
        result: dict[str, list[tuple[str, str]]] = {}
        for row in rows:
            user_id = str(row[0])
            result.setdefault(user_id, []).append((str(row[1]), str(row[2])))
        return result

    return transaction(work, provider=provider)
