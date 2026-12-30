"""Rollout-group domain logic and REST handlers (add-project-hierarchy-model,
task 2.1; design › Handlers and modules; threat-model E1/I1).

A rollout group is a sub-project of a customer project: an id, a name, an
optional **own** project manager and member sites. A group without an own PM
is governed by the project's PM. The commands are TMF630 REST operations on
the delivered router, each wrapped in the delivered ``tmf_handler`` (auth
required-by-default, ``Idempotency-Key`` required, correlation id echoed) and
authorized by the new customer-scoped Cedar action ``manageRolloutGroup``
(fail closed — a policy-service outage is a 503, never access):

| Operation                                         | Handler                         |
|---------------------------------------------------|---------------------------------|
| ``GET /rolloutGroup``                             | ``list_rollout_group``          |
| ``POST /rolloutGroup``                            | ``create_rollout_group``        |
| ``GET /rolloutGroup/{id}``                        | ``get_rollout_group``           |
| ``PATCH /rolloutGroup/{id}``                      | ``update_rollout_group``        |
| ``POST /rolloutGroup/{id}/assignManager``         | ``assign_rollout_group_manager``|
| ``POST /rolloutGroup/{id}/assignSite``            | ``assign_rollout_group_site``   |
| ``POST /rolloutGroup/{id}/removeSite``            | ``remove_rollout_group_site``   |

Reads reuse the delivered ``readProjectData`` scoping (one collection decision
plus the PM row-filter; a per-item decision resolving the group's customer for
``GET /rolloutGroup/{id}``).

Enforced invariants:

- a group's own PM must be an **active project manager assigned to the
  project's customer** (checked through the decision-time identity directory
  mirror — 400 naming the reason, the group unchanged);
- a site belongs to **at most one** group (assigning a site already in another
  group is a 400 naming the site; removing a site from its group while
  ``unreleased`` is allowed);
- a ``released`` site cannot be removed from its group (409 ``SiteReleased``
  naming the site and its state — the released lifecycle is final);
- an empty, missing or **whitespace-only** name is a 400 (the closed body
  rejects it at the boundary; the DDL ``CHECK (length(btrim(name)) > 0)`` is
  the second line of defence) with no group created;
- the PATCH body is closed against ``{name}`` (a non-patchable key is a 400).

Events: exactly one ``RolloutGroupCreateEvent`` per created group and exactly
one ``RolloutGroupStateChangeEvent`` per rename / own-PM assign-clear / site
membership change, written through the transactional outbox in the **same**
DSQL transaction as the change and published after commit. Rejected and
duplicate commands publish nothing (the transaction never commits, and a
duplicate under the same ``Idempotency-Key`` replays the original response
without re-executing).

Audit: every site membership change writes one ``projectSite`` ``update``
audit entry (old/new ``rolloutGroupId``, verified actor, correlation id) in
the same transaction — the delivered per-component audit vocabulary
(``projectSite``/``projectTask``/``raItem``) carries no ``rolloutGroup``
entity type, so the group-level commands rely on the delivered event trail
with its populated ``correlationid`` (recorded as an advisory on the board).

Releases (task 2.2; design › Workflows › release command) are execution
batches within a rollout group: ``POST /release`` (created ``pending``),
``POST /release/{id}/addSite`` / ``removeSite`` (membership allowed only while
``pending``) and ``POST /release/{id}/release`` — the atomic release in **one**
DSQL transaction: a release already ``released`` under a new key is 409
``ReleaseAlreadyReleased``; a batch holding an already-``released`` site is
409 ``SiteAlreadyReleased`` naming the site and its state (release stays
``pending``, no site change, no event); otherwise the release flips to
``released`` with ``released_at`` and every site moves
``unreleased → released``, writing one ``ReleaseStateChangeEvent`` + one
``ProjectSiteStateChangeEvent`` per site and one ``projectSite``
``stateChange`` audit entry per site as part of the same transaction. A
release holds one or more sites of its group; a site is in at most one
release. Commands are authorized by the customer-scoped Cedar action
``manageRelease`` (fail closed — a policy-service outage is a 503). Reads
reuse the delivered ``readProjectData`` scoping.

All SQL is parameterized (``%s``-bound only) and the table/column names are
code constants (AGENTS.md §8.4).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor, _rows_of
from galaxy_common.directory import covers_customer, is_active_project_manager
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from project_management import audit, deps, domain, events, reads, repository
from project_management.config import BASE_PATH, auth_config
from project_management.models import (
    RolloutGroupCreate,
    RolloutGroupManagerCommand,
    RolloutGroupPatch,
    RolloutGroupSiteCommand,
)

__all__ = [
    "RELEASE_FIELDS",
    "RELEASE_REQUIRED",
    "ROLLOUT_GROUP_FIELDS",
    "ROLLOUT_GROUP_PATCHABLE",
    "ROLLOUT_GROUP_REQUIRED",
    "ReleaseCreate",
    "ReleaseSiteCommand",
    "add_release_site",
    "add_release_site_handler",
    "assign_rollout_group_manager",
    "assign_rollout_group_manager_handler",
    "assign_rollout_group_site",
    "assign_rollout_group_site_handler",
    "create_release",
    "create_release_handler",
    "create_rollout_group",
    "create_rollout_group_handler",
    "get_release",
    "get_release_handler",
    "get_rollout_group",
    "get_rollout_group_handler",
    "list_release",
    "list_release_handler",
    "list_rollout_group",
    "list_rollout_group_handler",
    "release_release",
    "release_release_handler",
    "remove_release_site",
    "remove_release_site_handler",
    "remove_rollout_group_site",
    "remove_rollout_group_site_handler",
    "update_rollout_group",
    "update_rollout_group_handler",
    "validate_group_name",
    "validate_own_project_manager",
]

#: The customer-scoped Cedar action for every group command (design ›
#: Security and IAM; identity-stack Cedar schema) and its decision resource.
_MANAGE_ACTION = "manageRolloutGroup"
_ROLLOUT_GROUP_RESOURCE = "RolloutGroup"

#: The customer-scoped Cedar action for every release command and its
#: decision resource (design › Security and IAM; identity-stack schema).
_MANAGE_RELEASE_ACTION = "manageRelease"
_RELEASE_RESOURCE = "Release"

#: The release lifecycle states (contract › ReleaseState) and the site
#: unreleased state (contract › SiteReleaseState).
_PENDING = "pending"
_UNRELEASED = "unreleased"

#: The patchable set (contract › RolloutGroupPatch — closed against ``{name}``).
ROLLOUT_GROUP_PATCHABLE = frozenset({"name"})

#: The ``fields=`` allow-list (contract › RolloutGroupFields — every
#: attribute) and the contract ``required`` attributes (identity excluded)
#: that always survive a projection.
ROLLOUT_GROUP_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "customerExternalId",
        "name",
        "ownProjectManagerUserId",
        "memberSites",
        "createdDate",
        "lastUpdated",
    }
)
ROLLOUT_GROUP_REQUIRED = frozenset({"customerProjectId", "name"})

#: The release ``fields=`` allow-list (contract › ReleaseFields — every
#: attribute) and the contract ``required`` attributes (identity excluded)
#: that always survive a projection.
RELEASE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "rolloutGroupId",
        "customerProjectId",
        "state",
        "sites",
        "createdDate",
        "releasedDate",
        "lastUpdated",
    }
)
RELEASE_REQUIRED = frozenset({"rolloutGroupId", "customerProjectId", "state"})

#: The released lifecycle state (shared by the site and release states) —
#: final; a released site leaves no group and a released release's membership
#: is final.
_RELEASED = "released"


# --------------------------------------------------------------------------
# Closed release command bodies (task 2.2; contracts/openapi/project-management
# .yaml — ReleaseCreate / ReleaseSiteCommand; threat-model T1)
# --------------------------------------------------------------------------


class _ClosedBody(BaseModel):
    """Closed (``extra="forbid"``) base for the release command bodies — an
    unknown key is a 400, never silently dropped (mass assignment, T1)."""

    model_config = ConfigDict(extra="forbid")


class ReleaseCreate(_ClosedBody):
    """The release-create payload (contract › ``ReleaseCreate``, closed
    against ``{rolloutGroupId, siteIds}``). ``siteIds`` holds one or more of
    the group's sites — an empty release is rejected 400 by the boundary."""

    rolloutGroupId: str = Field(min_length=1)
    siteIds: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)


class ReleaseSiteCommand(_ClosedBody):
    """The addSite / removeSite payload (contract › ``ReleaseSiteCommand``,
    closed against ``{siteId}``)."""

    siteId: str = Field(min_length=1)


# --------------------------------------------------------------------------
# SQL (parameterized; identifiers are fixed code constants)
# --------------------------------------------------------------------------

_GROUP_COLUMNS = (
    "id",
    "customer_project_id",
    "customer_external_id",
    "name",
    "own_pm_user_id",
    "created_at",
    "updated_at",
)
_SELECT_GROUP = (
    "SELECT id, customer_project_id, customer_external_id, name, "
    "own_pm_user_id, created_at, updated_at FROM project_rollout_group"
)
_SELECT_GROUP_BY_ID = _SELECT_GROUP + " WHERE id = %s"
_INSERT_GROUP = (
    "INSERT INTO project_rollout_group "
    "(id, customer_project_id, customer_external_id, name, own_pm_user_id, "
    "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_UPDATE_GROUP_NAME = (
    "UPDATE project_rollout_group SET name = %s, updated_at = now() WHERE id = %s"
)
_UPDATE_GROUP_PM = (
    "UPDATE project_rollout_group SET own_pm_user_id = %s, updated_at = now() "
    "WHERE id = %s"
)

_SITE_COLUMNS = (
    "id",
    "customer_project_id",
    "site_code",
    "site_name",
    "release_state",
    "rollout_group_id",
)
_SITE_SELECT = (
    "SELECT id, customer_project_id, site_code, site_name, release_state, "
    "rollout_group_id FROM project_site"
)
_SELECT_SITE_WITH_STATE = _SITE_SELECT + " WHERE id = %s"
#: Batched site reads (``= ANY(%s)``, deterministic ``ORDER BY site_code`` —
#: F-06: one query per collection, never one per site).
_SELECT_SITES_BY_IDS = _SITE_SELECT + " WHERE id = ANY(%s) ORDER BY site_code"
_SELECT_GROUP_MEMBER_SITES = (
    _SITE_SELECT + " WHERE rollout_group_id = %s ORDER BY site_code"
)
_SELECT_GROUP_MEMBER_SITES_FOR_GROUPS = (
    _SITE_SELECT + " WHERE rollout_group_id = ANY(%s) ORDER BY site_code"
)
_UPDATE_SITE_GROUP = (
    "UPDATE project_site SET rollout_group_id = %s, updated_at = now() WHERE id = %s"
)

# Release SQL (project_release, project_release_site — migrations 0146/0147;
# the release membership table is never joined: two parameterized reads, the
# in-memory fake's fixed vocabulary).
_RELEASE_COLUMNS = (
    "id",
    "rollout_group_id",
    "customer_project_id",
    "state",
    "released_at",
    "created_at",
    "updated_at",
)
_SELECT_RELEASE = (
    "SELECT id, rollout_group_id, customer_project_id, state, released_at, "
    "created_at, updated_at FROM project_release"
)
_SELECT_RELEASE_BY_ID = _SELECT_RELEASE + " WHERE id = %s"
_INSERT_RELEASE = (
    "INSERT INTO project_release (id, rollout_group_id, customer_project_id, "
    "state, released_at, created_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_UPDATE_RELEASE_RELEASED = (
    "UPDATE project_release SET state = %s, released_at = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_TOUCH_RELEASE = "UPDATE project_release SET updated_at = now() WHERE id = %s"

_INSERT_RELEASE_SITE = (
    "INSERT INTO project_release_site (release_id, site_id, created_at) "
    "VALUES (%s, %s, %s)"
)
_DELETE_RELEASE_SITE = (
    "DELETE FROM project_release_site WHERE release_id = %s AND site_id = %s"
)
_SELECT_RELEASE_SITE_IDS = (
    "SELECT site_id FROM project_release_site WHERE release_id = %s"
)
_SELECT_RELEASE_SITES_FOR_RELEASES = (
    "SELECT release_id, site_id FROM project_release_site WHERE release_id = ANY(%s)"
)
_SELECT_RELEASE_FOR_SITE = (
    "SELECT release_id FROM project_release_site WHERE site_id = %s"
)
_SELECT_RELEASES_FOR_SITES = (
    "SELECT site_id, release_id FROM project_release_site WHERE site_id = ANY(%s)"
)
_UPDATE_SITE_RELEASE_STATE = (
    "UPDATE project_site SET release_state = %s, updated_at = now() "
    "WHERE id = %s AND release_state = %s"
)


# --------------------------------------------------------------------------
# Row mapping + reads
# --------------------------------------------------------------------------


def _row_to_dict(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


def _group_row(conn: Executor, group_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_GROUP_BY_ID, (group_id,)))
    if not rows:
        return None
    return _row_to_dict(_GROUP_COLUMNS, rows[0])


def _member_site_rows(conn: Executor, group_id: str) -> list[dict[str, Any]]:
    rows = _rows_of(conn.execute(_SELECT_GROUP_MEMBER_SITES, (group_id,)))
    return [_row_to_dict(_SITE_COLUMNS, row) for row in rows]


def _member_site_rows_for_groups(
    conn: Executor, group_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The member-site rows of every group in one batched read, keyed by group
    id (deterministic site-code order — F-06: no per-group read)."""
    members: dict[str, list[dict[str, Any]]] = {group_id: [] for group_id in group_ids}
    if not group_ids:
        return members
    rows = _rows_of(
        conn.execute(_SELECT_GROUP_MEMBER_SITES_FOR_GROUPS, (list(group_ids),))
    )
    for row in rows:
        item = _row_to_dict(_SITE_COLUMNS, row)
        members.setdefault(str(item.get("rollout_group_id")), []).append(item)
    return members


def _site_row(conn: Executor, site_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_SITE_WITH_STATE, (site_id,)))
    if not rows:
        return None
    return _row_to_dict(_SITE_COLUMNS, rows[0])


def _site_rows_for_ids(conn: Executor, site_ids: Sequence[str]) -> list[dict[str, Any]]:
    """The site rows for ``site_ids`` in one batched query, ordered by
    ``site_code`` (F-06)."""
    if not site_ids:
        return []
    rows = _rows_of(conn.execute(_SELECT_SITES_BY_IDS, (list(site_ids),)))
    result = [_row_to_dict(_SITE_COLUMNS, row) for row in rows]
    result.sort(key=lambda row: str(row.get("site_code") or ""))
    return result


def _list_groups(
    conn: Executor,
    *,
    offset: int,
    limit: int,
    customer_project_id: str | None,
    project_ids: list[str] | None,
) -> tuple[int, list[dict[str, Any]]]:
    """The customer-scoped group collection (count + page, parameterized)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    count_rows = _rows_of(
        conn.execute(db.count_from("project_rollout_group", where=where), tuple(params))
    )
    total = int(count_rows[0][0]) if count_rows else 0
    page_sql = db.select_from(
        _GROUP_COLUMNS,
        "project_rollout_group",
        where=where,
        order_by=("created_at",),
        limit_offset=True,
    )
    page_rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
    return total, [_row_to_dict(_GROUP_COLUMNS, row) for row in page_rows]


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _release_row(conn: Executor, release_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_RELEASE_BY_ID, (release_id,)))
    if not rows:
        return None
    return _row_to_dict(_RELEASE_COLUMNS, rows[0])


def _release_member_ids(conn: Executor, release_id: str) -> list[str]:
    rows = _rows_of(conn.execute(_SELECT_RELEASE_SITE_IDS, (release_id,)))
    return [str(row[0]) for row in rows]


def _release_site_rows(conn: Executor, release_id: str) -> list[dict[str, Any]]:
    """The release's member site rows, ordered by ``site_code`` (deterministic
    event and response ordering) — two batched queries (membership ids then
    the sites ``= ANY``), never one query per site (F-06)."""
    rows = _rows_of(conn.execute(_SELECT_RELEASE_SITE_IDS, (release_id,)))
    if not rows:
        return []
    return _site_rows_for_ids(conn, [str(row[0]) for row in rows])


def _release_site_rows_for_releases(
    conn: Executor, release_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The member site rows of every release in one page in two batched reads
    (membership + sites ``= ANY``), keyed by release id and ordered by
    ``site_code`` within each release (F-06: no per-release/per-site reads)."""
    result: dict[str, list[dict[str, Any]]] = {
        release_id: [] for release_id in release_ids
    }
    if not release_ids:
        return result
    membership_rows = _rows_of(
        conn.execute(_SELECT_RELEASE_SITES_FOR_RELEASES, (list(release_ids),))
    )
    site_ids = list(dict.fromkeys(str(row[1]) for row in membership_rows))
    site_rows = (
        _rows_of(conn.execute(_SELECT_SITES_BY_IDS, (site_ids,))) if site_ids else []
    )
    by_site = {
        str(item["id"]): item
        for item in (_row_to_dict(_SITE_COLUMNS, row) for row in site_rows)
    }
    for row in membership_rows:
        release_id = str(row[0])
        site = by_site.get(str(row[1]))
        if site is not None:
            result.setdefault(release_id, []).append(site)
    for members in result.values():
        members.sort(key=lambda row: str(row.get("site_code") or ""))
    return result


def _release_for_site(conn: Executor, site_id: str) -> str | None:
    """The release holding ``site_id``, or None (a site is in at most one
    release — the ``UNIQUE (site_id)`` constraint is the backstop)."""
    rows = _rows_of(conn.execute(_SELECT_RELEASE_FOR_SITE, (site_id,)))
    if not rows:
        return None
    return str(rows[0][0])


def _list_releases(
    conn: Executor,
    *,
    offset: int,
    limit: int,
    rollout_group_id: str | None,
    customer_project_id: str | None,
    project_ids: list[str] | None,
    state: str | None,
) -> tuple[int, list[dict[str, Any]]]:
    """The customer-scoped release collection (count + page, parameterized)."""
    where: list[str] = []
    params: list[Any] = []
    if rollout_group_id is not None:
        where.append("rollout_group_id = %s")
        params.append(rollout_group_id)
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    if state is not None:
        where.append("state = %s")
        params.append(state)
    count_rows = _rows_of(
        conn.execute(db.count_from("project_release", where=where), tuple(params))
    )
    total = int(count_rows[0][0]) if count_rows else 0
    page_sql = db.select_from(
        _RELEASE_COLUMNS,
        "project_release",
        where=where,
        order_by=("created_at",),
        limit_offset=True,
    )
    page_rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
    return total, [_row_to_dict(_RELEASE_COLUMNS, row) for row in page_rows]


# --------------------------------------------------------------------------
# Validation + error helpers
# --------------------------------------------------------------------------


def _validation_error(exc: ValidationError) -> TmfApiError:
    """The first Pydantic error as a 400 ``InvalidInput`` naming the field."""
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def validate_group_name(name: str) -> None:
    """400 ``InvalidInput`` for an empty or whitespace-only group name (the
    closed body rejects it at the boundary; this re-asserts it for defence in
    depth — review-focus item 2)."""
    if not name.strip():
        raise domain.invalid_input("field 'name' must not be blank")


def validate_own_project_manager(
    user_id: str, customer_external_id: str, *, provider: Any = None
) -> None:
    """Enforce the own-PM rule: the user must be an **active project manager
    assigned to the project's customer** (else 400 naming the reason — spec
    scenarios "Assigning a manager not assigned to the customer is rejected"
    and "Assigning a non-project-manager is rejected"; threat-model E1)."""
    effective_provider = provider if provider is not None else deps.get_provider()
    if not is_active_project_manager(user_id, effective_provider):
        raise domain.invalid_input(f"user '{user_id}' is not an active project manager")
    if not covers_customer(user_id, customer_external_id, effective_provider):
        raise domain.invalid_input(
            f"user '{user_id}' is not assigned to customer '{customer_external_id}'"
        )


def _site_label(site: dict[str, Any]) -> str:
    """The site's user-facing label (its code, falling back to the id)."""
    code = site.get("site_code")
    return str(code) if code else str(site["id"])


def _site_in_other_group(site: dict[str, Any], other_group_id: str) -> TmfApiError:
    return domain.invalid_input(
        f"site '{_site_label(site)}' ({site['id']}) is already in rollout group "
        f"'{other_group_id}'"
    )


def _site_not_member(site: dict[str, Any], group_id: str) -> TmfApiError:
    return domain.invalid_input(
        f"site '{_site_label(site)}' is not a member of rollout group '{group_id}'"
    )


def _site_other_project(site: dict[str, Any], project_id: str) -> TmfApiError:
    return domain.invalid_input(
        f"site '{_site_label(site)}' does not belong to project '{project_id}'"
    )


def _site_released(site: dict[str, Any], group_id: str) -> TmfApiError:
    """409 ``SiteReleased`` — a released site cannot leave its group (spec
    "Removing a released site from its group is refused"; error model)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="SiteReleased",
        message=(
            f"Site '{_site_label(site)}' is '{_RELEASED}' and cannot be removed "
            f"from rollout group '{group_id}'"
        ),
    )


def _release_already_released(release_id: str) -> TmfApiError:
    """409 ``ReleaseAlreadyReleased`` — releasing an already-released release
    under a new idempotency key (error model; contract example message)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ReleaseAlreadyReleased",
        message=f"Release '{release_id}' is already '{_RELEASED}'",
    )


def _site_already_released(site: dict[str, Any], release_id: str) -> TmfApiError:
    """409 ``SiteAlreadyReleased`` — a site in the batch is already
    ``released``; the release stays ``pending`` (error model; contract
    example message names the site and its state)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="SiteAlreadyReleased",
        message=(
            f"Site '{_site_label(site)}' is already '{_RELEASED}'; release "
            f"'{release_id}' stays '{_PENDING}'"
        ),
    )


def _release_membership_final(release_id: str) -> TmfApiError:
    """409 ``StateConflict`` — a membership change on a ``released`` release;
    membership is final once released."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=(f"Release '{release_id}' is '{_RELEASED}'; its membership is final"),
    )


def _site_not_in_group(site: dict[str, Any], group_id: str) -> TmfApiError:
    """400 ``InvalidInput`` — the site is not a member of the release's rollout
    group (a site of another group is rejected naming the site)."""
    current = site.get("rollout_group_id")
    if current is not None and str(current) != group_id:
        message = (
            f"site '{_site_label(site)}' belongs to rollout group '{current}', "
            f"not '{group_id}'"
        )
    else:
        message = f"site '{_site_label(site)}' is not in rollout group '{group_id}'"
    return domain.invalid_input(message)


def _site_already_in_release(site: dict[str, Any], release_id: str) -> TmfApiError:
    """400 ``InvalidInput`` — the site is already in a release (a site is in at
    most one release)."""
    return domain.invalid_input(
        f"site '{_site_label(site)}' is already in release '{release_id}'"
    )


def _site_not_in_release(site: dict[str, Any], release_id: str) -> TmfApiError:
    """400 ``InvalidInput`` — removeSite names a site that is not in the
    release."""
    return domain.invalid_input(
        f"site '{_site_label(site)}' is not in release '{release_id}'"
    )


def _release_must_hold_site(release_id: str) -> TmfApiError:
    """400 ``InvalidInput`` — a release holds one or more sites; removing its
    last site is refused."""
    return domain.invalid_input(f"release '{release_id}' must hold at least one site")


def _site_does_not_exist(site_id: str) -> TmfApiError:
    """400 ``InvalidInput`` — a createRelease ``siteIds`` entry names a site
    that does not exist (the create contract declares no 404)."""
    return domain.invalid_input(f"field 'siteIds' site '{site_id}' does not exist")


# --------------------------------------------------------------------------
# Authorization, load helpers and the audit hook
# --------------------------------------------------------------------------


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _authorize_manage(*, resource_id: str | None, target_customer: str) -> None:
    """The customer-scoped ``manageRolloutGroup`` decision (fail closed — a
    policy-service outage is a 503 ``PolicyServiceUnavailable``, never access;
    an unassigned caller is a 403 with no data)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_ROLLOUT_GROUP_RESOURCE,
        resource_id=resource_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _load_group(group_id: str) -> dict[str, Any]:
    row = db.transaction(
        lambda conn: _group_row(conn, group_id), provider=deps.get_provider()
    )
    if row is None:
        raise domain.not_found("rollout group", group_id)
    return row


def _load_site(site_id: str) -> dict[str, Any]:
    """Load one site (404 when unknown — a non-UUID id addresses nothing)."""
    try:
        uuid.UUID(site_id)
    except ValueError:
        raise domain.not_found("project site", site_id) from None
    row = db.transaction(
        lambda conn: _site_row(conn, site_id), provider=deps.get_provider()
    )
    if row is None:
        raise domain.not_found("project site", site_id)
    return row


def _authorize_release(*, resource_id: str | None, target_customer: str) -> None:
    """The customer-scoped ``manageRelease`` decision (fail closed — a
    policy-service outage is a 503 ``PolicyServiceUnavailable``, never access;
    an unassigned caller is a 403 with no data)."""
    authorize(
        action=_MANAGE_RELEASE_ACTION,
        resource=_RELEASE_RESOURCE,
        resource_id=resource_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _load_release(release_id: str) -> tuple[dict[str, Any], str]:
    """Load one release and its project's customer (404 when unknown)."""
    try:
        uuid.UUID(release_id)
    except ValueError:
        raise domain.not_found("release", release_id) from None

    def work(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
        row = _release_row(conn, release_id)
        if row is None:
            return None, None
        customer = reads._project_customer(conn, str(row["customer_project_id"]))
        return row, customer

    row, customer = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("release", release_id)
    return row, customer


def _write_membership_audit(
    conn: Executor,
    *,
    site_id: str,
    old_group_id: str | None,
    new_group_id: str | None,
) -> None:
    """One ``projectSite`` ``update`` audit entry per site membership change
    (same transaction; verified actor; correlation id) — the delivered
    per-component audit trail."""
    audit.write(
        conn,
        entity_type="projectSite",
        entity_id=site_id,
        action="update",
        actor=audit.actor_for(current_caller()),
        correlation_id=_correlation_id(),
        old_values={"rolloutGroupId": old_group_id},
        new_values={"rolloutGroupId": new_group_id},
        context={
            "field": "rolloutGroupId",
            "rolloutGroupId": new_group_id,
        },
    )


# --------------------------------------------------------------------------
# Read handlers (delivered readProjectData scoping)
# --------------------------------------------------------------------------


def list_rollout_group(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/rolloutGroup`` — the groups of the
    caller's assigned customers' projects, paged with ``X-Total-Count`` /
    ``X-Result-Count`` and filtering by ``customerProjectId``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, ROLLOUT_GROUP_FIELDS)
    project_filter = reads.parse_filter(request, "customerProjectId")
    scope = reads._authorize_collection()
    customer_project_id, project_ids = reads._subresource_project_ids(
        customer_project_filter=project_filter, scope=scope
    )

    def work(
        conn: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        total, groups = _list_groups(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=customer_project_id,
            project_ids=project_ids,
        )
        member_sites = _member_site_rows_for_groups(
            conn, [str(group["id"]) for group in groups]
        )
        return total, groups, member_sites

    total, groups, member_sites = db.transaction(work, provider=deps.get_provider())
    items = reads.apply_fields(
        [
            events.rollout_group_to_resource(
                group, member_sites.get(str(group["id"]), []), BASE_PATH
            )
            for group in groups
        ],
        fields,
        ROLLOUT_GROUP_REQUIRED,
    )
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def get_rollout_group(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/rolloutGroup/{id}`` — a per-item
    ``readProjectData`` decision on the group's project customer."""
    fields = reads.parse_fields(request, ROLLOUT_GROUP_FIELDS)
    group_id = str(reads.uuid_or_404(reads.path_id(request, "rolloutGroup")))

    def work(conn: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        row = _group_row(conn, group_id)
        if row is None:
            return None, []
        return row, _member_site_rows(conn, group_id)

    row, member_rows = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise domain.not_found("rollout group", group_id)
    reads.authorize_item(group_id, str(row["customer_external_id"]))
    resource = events.rollout_group_to_resource(row, member_rows, BASE_PATH)
    return TmfResponse(
        200, reads.apply_fields_one(resource, fields, ROLLOUT_GROUP_REQUIRED)
    )


# --------------------------------------------------------------------------
# Create handler
# --------------------------------------------------------------------------


def create_rollout_group(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/rolloutGroup`` — create a rollout
    group (sub-project). The closed ``RolloutGroupCreate`` body rejects an
    empty, missing or whitespace-only name with a 400; the project is loaded
    and authorized (``manageRolloutGroup``); one ``RolloutGroupCreateEvent``
    is written in the same transaction as the insert."""
    if request.json is None:
        raise domain.invalid_input("a rolloutGroup body is required")
    try:
        body = RolloutGroupCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    validate_group_name(body.name)

    project = db.transaction(
        lambda conn: repository.get_project_by_id(conn, body.customerProjectId),
        provider=deps.get_provider(),
    )
    if project is None:
        raise domain.invalid_input(
            f"field 'customerProjectId' '{body.customerProjectId}' does not exist"
        )
    customer_external_id = str(project["customer_external_id"])
    _authorize_manage(resource_id=None, target_customer=customer_external_id)

    group_id = str(uuid.uuid4())

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        now = datetime.now(UTC)
        conn.execute(
            _INSERT_GROUP,
            (
                group_id,
                body.customerProjectId,
                customer_external_id,
                body.name,
                None,
                now,
                now,
            ),
        )
        row = _group_row(conn, group_id)
        if row is None:  # pragma: no cover — the row was just inserted
            raise domain.not_found("rollout group", group_id)
        outbox = events.write_rollout_group_create_event(
            conn, row=row, member_site_rows=[], base_path=BASE_PATH
        )
        return row, [outbox]

    row, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    resource = events.rollout_group_to_resource(row, [], BASE_PATH)
    return TmfResponse(
        201,
        resource,
        headers={"Location": f"{BASE_PATH}/rolloutGroup/{group_id}"},
    )


# --------------------------------------------------------------------------
# Rename + own-PM commands
# --------------------------------------------------------------------------


def update_rollout_group(request: TmfRequest) -> TmfResponse:
    """``PATCH /tmf-api/projectManagement/v5/rolloutGroup/{id}``
    (``application/merge-patch+json``) — rename a rollout group. The body is
    closed against ``{name}``; anything else (or a null/blank name) is a 400.
    One ``RolloutGroupStateChangeEvent`` is written in the same transaction."""
    group_id = str(reads.uuid_or_404(reads.path_id(request, "rolloutGroup")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    domain.validate_patch_keys(request.json, ROLLOUT_GROUP_PATCHABLE)
    try:
        body = RolloutGroupPatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if "name" not in body.model_fields_set:
        raise domain.invalid_input("at least one patchable field is required")
    if body.name is None:
        raise domain.invalid_input("name must not be null")
    new_name = body.name
    validate_group_name(new_name)

    group = _load_group(group_id)
    _authorize_manage(
        resource_id=group_id, target_customer=str(group["customer_external_id"])
    )

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        conn.execute(_UPDATE_GROUP_NAME, (new_name, group_id))
        row = _group_row(conn, group_id)
        if row is None:  # pragma: no cover — the row was just updated
            raise domain.not_found("rollout group", group_id)
        member_rows = _member_site_rows(conn, group_id)
        outbox = events.write_rollout_group_state_change_event(
            conn, group_id=group_id, name=new_name
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        200, events.rollout_group_to_resource(row, member_rows, BASE_PATH)
    )


def assign_rollout_group_manager(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/rolloutGroup/{id}/assignManager`` —
    assign or clear the group's own project manager. ``userId: null`` clears
    it (the group is then governed by the project's PM). The target must be an
    active project manager assigned to the project's customer (else 400 and
    the group is unchanged). One ``RolloutGroupStateChangeEvent`` is written
    in the same transaction."""
    group_id = str(reads.uuid_or_404(reads.path_id(request, "rolloutGroup")))
    if request.json is None:
        raise domain.invalid_input("a command body is required")
    try:
        body = RolloutGroupManagerCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    group = _load_group(group_id)
    customer_external_id = str(group["customer_external_id"])
    _authorize_manage(resource_id=group_id, target_customer=customer_external_id)
    user_id = body.userId
    if user_id is not None:
        validate_own_project_manager(user_id, customer_external_id)

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        conn.execute(_UPDATE_GROUP_PM, (user_id, group_id))
        row = _group_row(conn, group_id)
        if row is None:  # pragma: no cover — the row was just updated
            raise domain.not_found("rollout group", group_id)
        member_rows = _member_site_rows(conn, group_id)
        outbox = events.write_rollout_group_state_change_event(
            conn,
            group_id=group_id,
            own_pm_user_id=user_id,
            set_own_pm=True,
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        200, events.rollout_group_to_resource(row, member_rows, BASE_PATH)
    )


# --------------------------------------------------------------------------
# Site membership commands
# --------------------------------------------------------------------------


def _parse_site_command(request: TmfRequest) -> RolloutGroupSiteCommand:
    if request.json is None:
        raise domain.invalid_input("a command body is required")
    try:
        return RolloutGroupSiteCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc


def assign_rollout_group_site(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/rolloutGroup/{id}/assignSite`` —
    assign a site of the group's project to the group. A site is in at most
    one group: a site already in another group is a 400 naming the site and
    the group is unchanged; a site already in this group is a no-op (200, no
    second event). One ``RolloutGroupStateChangeEvent`` is written in the
    same transaction, with the membership audit entry."""
    group_id = str(reads.uuid_or_404(reads.path_id(request, "rolloutGroup")))
    body = _parse_site_command(request)

    group = _load_group(group_id)
    _authorize_manage(
        resource_id=group_id, target_customer=str(group["customer_external_id"])
    )
    site = _load_site(body.siteId)
    project_id = str(group["customer_project_id"])
    if str(site["customer_project_id"]) != project_id:
        raise _site_other_project(site, project_id)
    current_group = site.get("rollout_group_id")
    if current_group is not None:
        if str(current_group) != group_id:
            raise _site_in_other_group(site, str(current_group))

        # Already a member: idempotent no-op — no change, no event.
        def read_current(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            row = _group_row(conn, group_id)
            if row is None:  # pragma: no cover — loaded above
                raise domain.not_found("rollout group", group_id)
            return row, _member_site_rows(conn, group_id)

        row, member_rows = db.transaction(read_current, provider=deps.get_provider())
        return TmfResponse(
            200, events.rollout_group_to_resource(row, member_rows, BASE_PATH)
        )

    site_id = str(site["id"])

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        conn.execute(_UPDATE_SITE_GROUP, (group_id, site_id))
        row = _group_row(conn, group_id)
        if row is None:  # pragma: no cover — loaded above
            raise domain.not_found("rollout group", group_id)
        member_rows = _member_site_rows(conn, group_id)
        _write_membership_audit(
            conn, site_id=site_id, old_group_id=None, new_group_id=group_id
        )
        outbox = events.write_rollout_group_state_change_event(
            conn, group_id=group_id, member_site_rows=member_rows
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        200, events.rollout_group_to_resource(row, member_rows, BASE_PATH)
    )


def remove_rollout_group_site(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/rolloutGroup/{id}/removeSite`` —
    remove a site from the group while it is still ``unreleased``. Removing a
    ``released`` site is refused 409 ``SiteReleased`` naming the site and its
    state (the group still lists the site; nothing is published). One
    ``RolloutGroupStateChangeEvent`` is written in the same transaction, with
    the membership audit entry."""
    group_id = str(reads.uuid_or_404(reads.path_id(request, "rolloutGroup")))
    body = _parse_site_command(request)

    group = _load_group(group_id)
    _authorize_manage(
        resource_id=group_id, target_customer=str(group["customer_external_id"])
    )
    site = _load_site(body.siteId)
    project_id = str(group["customer_project_id"])
    if str(site["customer_project_id"]) != project_id:
        raise _site_other_project(site, project_id)
    current_group = site.get("rollout_group_id")
    if current_group is None or str(current_group) != group_id:
        raise _site_not_member(site, group_id)
    if str(site.get("release_state")) == _RELEASED:
        raise _site_released(site, group_id)

    site_id = str(site["id"])

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        conn.execute(_UPDATE_SITE_GROUP, (None, site_id))
        row = _group_row(conn, group_id)
        if row is None:  # pragma: no cover — loaded above
            raise domain.not_found("rollout group", group_id)
        member_rows = _member_site_rows(conn, group_id)
        _write_membership_audit(
            conn, site_id=site_id, old_group_id=group_id, new_group_id=None
        )
        outbox = events.write_rollout_group_state_change_event(
            conn, group_id=group_id, member_site_rows=member_rows
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        200, events.rollout_group_to_resource(row, member_rows, BASE_PATH)
    )


# --------------------------------------------------------------------------
# Release reads (delivered readProjectData scoping)
# --------------------------------------------------------------------------


def list_release(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/release`` — the releases of the
    caller's assigned customers' projects, paged with ``X-Total-Count`` /
    ``X-Result-Count`` and filtering by ``rolloutGroupId``,
    ``customerProjectId`` and ``state``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, RELEASE_FIELDS)
    group_filter = reads.parse_filter(request, "rolloutGroupId")
    project_filter = reads.parse_filter(request, "customerProjectId")
    state = reads.parse_filter(request, "state")
    if state is not None and state not in (_PENDING, _RELEASED):
        raise domain.invalid_input("state must be one of pending, released")
    scope = reads._authorize_collection()
    customer_project_id, project_ids = reads._subresource_project_ids(
        customer_project_filter=project_filter, scope=scope
    )

    def work(
        conn: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        total, releases = _list_releases(
            conn,
            offset=offset,
            limit=limit,
            rollout_group_id=group_filter,
            customer_project_id=customer_project_id,
            project_ids=project_ids,
            state=state,
        )
        member_sites = _release_site_rows_for_releases(
            conn, [str(release["id"]) for release in releases]
        )
        return total, releases, member_sites

    total, releases, member_sites = db.transaction(work, provider=deps.get_provider())
    items = reads.apply_fields(
        [
            events.release_to_resource(
                release, member_sites.get(str(release["id"]), []), BASE_PATH
            )
            for release in releases
        ],
        fields,
        RELEASE_REQUIRED,
    )
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def get_release(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/release/{id}`` — a per-item
    ``readProjectData`` decision on the release's project customer."""
    fields = reads.parse_fields(request, RELEASE_FIELDS)
    release_id = str(reads.uuid_or_404(reads.path_id(request, "release")))

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
        row = _release_row(conn, release_id)
        if row is None:
            return None, None, []
        customer = reads._project_customer(conn, str(row["customer_project_id"]))
        return row, customer, _release_site_rows(conn, release_id)

    row, customer, member_rows = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("release", release_id)
    reads.authorize_item(release_id, customer)
    resource = events.release_to_resource(row, member_rows, BASE_PATH)
    return TmfResponse(200, reads.apply_fields_one(resource, fields, RELEASE_REQUIRED))


# --------------------------------------------------------------------------
# Release create + membership commands
# --------------------------------------------------------------------------


def _parse_release_site_command(request: TmfRequest) -> ReleaseSiteCommand:
    if request.json is None:
        raise domain.invalid_input("a command body is required")
    try:
        return ReleaseSiteCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc


def create_release(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/release`` — create a release
    (execution batch) in a rollout group, ``pending``, holding one or more of
    that group's sites. An empty release, a site of another group (or in no
    group), or a site already in a release is a 400 and nothing is stored.
    One ``ReleaseCreateEvent`` is written in the same transaction."""
    if request.json is None:
        raise domain.invalid_input("a release body is required")
    try:
        body = ReleaseCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # A site is in at most one release: duplicate ids in the payload collapse
    # to one membership entry (order preserved).
    site_ids = list(dict.fromkeys(body.siteIds))
    try:
        uuid.UUID(body.rolloutGroupId)
    except ValueError:
        raise domain.invalid_input(
            f"field 'rolloutGroupId' '{body.rolloutGroupId}' does not exist"
        ) from None

    group = db.transaction(
        lambda conn: _group_row(conn, body.rolloutGroupId),
        provider=deps.get_provider(),
    )
    if group is None:
        raise domain.invalid_input(
            f"field 'rolloutGroupId' '{body.rolloutGroupId}' does not exist"
        )
    customer_external_id = str(group["customer_external_id"])
    _authorize_release(resource_id=None, target_customer=customer_external_id)
    project_id = str(group["customer_project_id"])
    group_id = str(group["id"])
    release_id = str(uuid.uuid4())

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        # Validate every site first: any invalid site rejects the whole create
        # (nothing stored, no partial membership). The sites and their release
        # membership are read in two batched queries (F-06).
        for site_id in site_ids:
            try:
                uuid.UUID(site_id)
            except ValueError:
                raise _site_does_not_exist(site_id) from None
        site_rows = _rows_of(conn.execute(_SELECT_SITES_BY_IDS, (site_ids,)))
        sites_by_id = {
            str(item["id"]): item
            for item in (_row_to_dict(_SITE_COLUMNS, row) for row in site_rows)
        }
        membership_rows = _rows_of(
            conn.execute(_SELECT_RELEASES_FOR_SITES, (site_ids,))
        )
        release_by_site = {str(row[0]): str(row[1]) for row in membership_rows}
        member_rows: list[dict[str, Any]] = []
        for site_id in site_ids:
            site = sites_by_id.get(site_id)
            if site is None:
                raise _site_does_not_exist(site_id)
            if str(site["customer_project_id"]) != project_id:
                raise _site_other_project(site, project_id)
            current_group = site.get("rollout_group_id")
            if current_group is None or str(current_group) != group_id:
                raise _site_not_in_group(site, group_id)
            existing_release = release_by_site.get(site_id)
            if existing_release is not None:
                raise _site_already_in_release(site, existing_release)
            member_rows.append(site)
        now = datetime.now(UTC)
        conn.execute(
            _INSERT_RELEASE,
            (release_id, group_id, project_id, _PENDING, None, now, now),
        )
        for site_id in site_ids:
            conn.execute(_INSERT_RELEASE_SITE, (release_id, site_id, now))
        row = _release_row(conn, release_id)
        if row is None:  # pragma: no cover — the row was just inserted
            raise domain.not_found("release", release_id)
        member_rows.sort(key=lambda site_row: str(site_row.get("site_code") or ""))
        outbox = events.write_release_create_event(
            conn, row=row, member_site_rows=member_rows, base_path=BASE_PATH
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    resource = events.release_to_resource(row, member_rows, BASE_PATH)
    return TmfResponse(
        201,
        resource,
        headers={"Location": f"{BASE_PATH}/release/{release_id}"},
    )


def add_release_site(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/release/{id}/addSite`` — add a site
    of the release's group to a ``pending`` release. A membership change on a
    ``released`` release is 409 ``StateConflict``; a site of another group,
    in no group, or already in another release is a 400 naming the site; a
    site already in this release is an idempotent no-op (no second event). One
    ``ReleaseStateChangeEvent`` is written in the same transaction."""
    release_id = str(reads.uuid_or_404(reads.path_id(request, "release")))
    body = _parse_release_site_command(request)
    _, customer = _load_release(release_id)
    _authorize_release(resource_id=release_id, target_customer=customer)

    def work(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        release = _release_row(conn, release_id)
        if release is None:  # pragma: no cover — loaded above
            raise domain.not_found("release", release_id)
        if str(release["state"]) == _RELEASED:
            raise _release_membership_final(release_id)
        try:
            uuid.UUID(body.siteId)
        except ValueError:
            raise domain.not_found("project site", body.siteId) from None
        site = _site_row(conn, body.siteId)
        if site is None:
            raise domain.not_found("project site", body.siteId)
        project_id = str(release["customer_project_id"])
        if str(site["customer_project_id"]) != project_id:
            raise _site_other_project(site, project_id)
        group_id = str(release["rollout_group_id"])
        current_group = site.get("rollout_group_id")
        if current_group is None or str(current_group) != group_id:
            raise _site_not_in_group(site, group_id)
        existing_release = _release_for_site(conn, str(site["id"]))
        if existing_release is not None:
            if existing_release == release_id:
                # Already a member: idempotent no-op — no change, no event.
                member_rows = _release_site_rows(conn, release_id)
                return release, member_rows, []
            raise _site_already_in_release(site, existing_release)
        conn.execute(
            _INSERT_RELEASE_SITE, (release_id, str(site["id"]), datetime.now(UTC))
        )
        conn.execute(_TOUCH_RELEASE, (release_id,))
        row = _release_row(conn, release_id)
        if row is None:  # pragma: no cover — the row was just touched
            raise domain.not_found("release", release_id)
        member_rows = _release_site_rows(conn, release_id)
        outbox = events.write_release_state_change_event(
            conn, row=row, member_site_rows=member_rows
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.release_to_resource(row, member_rows, BASE_PATH))


def remove_release_site(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/release/{id}/removeSite`` — remove a
    site from a ``pending`` release. A membership change on a ``released``
    release is 409 ``StateConflict``; removing the release's last site is a
    400 (a release holds one or more sites); a site not in the release is a
    400 naming the site. One ``ReleaseStateChangeEvent`` is written in the
    same transaction."""
    release_id = str(reads.uuid_or_404(reads.path_id(request, "release")))
    body = _parse_release_site_command(request)
    _, customer = _load_release(release_id)
    _authorize_release(resource_id=release_id, target_customer=customer)

    def work(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        release = _release_row(conn, release_id)
        if release is None:  # pragma: no cover — loaded above
            raise domain.not_found("release", release_id)
        if str(release["state"]) == _RELEASED:
            raise _release_membership_final(release_id)
        try:
            uuid.UUID(body.siteId)
        except ValueError:
            raise domain.not_found("project site", body.siteId) from None
        site = _site_row(conn, body.siteId)
        if site is None:
            raise domain.not_found("project site", body.siteId)
        if _release_for_site(conn, str(site["id"])) != release_id:
            raise _site_not_in_release(site, release_id)
        if len(_release_member_ids(conn, release_id)) <= 1:
            raise _release_must_hold_site(release_id)
        conn.execute(_DELETE_RELEASE_SITE, (release_id, str(site["id"])))
        conn.execute(_TOUCH_RELEASE, (release_id,))
        row = _release_row(conn, release_id)
        if row is None:  # pragma: no cover — the row was just touched
            raise domain.not_found("release", release_id)
        member_rows = _release_site_rows(conn, release_id)
        outbox = events.write_release_state_change_event(
            conn, row=row, member_site_rows=member_rows
        )
        return row, member_rows, [outbox]

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.release_to_resource(row, member_rows, BASE_PATH))


# --------------------------------------------------------------------------
# The atomic release command
# --------------------------------------------------------------------------


def release_release(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/release/{id}/release`` — release the
    release: every member site transitions ``unreleased → released``
    **atomically** in one DSQL transaction.

    - an already-``released`` release under a new key is 409
      ``ReleaseAlreadyReleased`` (the same key replays the original result
      through the idempotency gateway);
    - a batch holding an already-``released`` site is refused 409
      ``SiteAlreadyReleased`` naming the site and its state — the release
      stays ``pending``, no site changes, no event;
    - else the release flips to ``released`` (``released_at`` set) and every
      site moves to ``released``; one ``ReleaseStateChangeEvent`` and one
      ``ProjectSiteStateChangeEvent`` per site and one ``projectSite``
      ``stateChange`` audit entry per site are written in the same
      transaction; OCC retry is the delivered ``db.transaction`` wrapper's.
    """
    release_id = str(reads.uuid_or_404(reads.path_id(request, "release")))
    _, customer = _load_release(release_id)
    _authorize_release(resource_id=release_id, target_customer=customer)

    def work(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
        release = _release_row(conn, release_id)
        if release is None:  # pragma: no cover — loaded above
            raise domain.not_found("release", release_id)
        if str(release["state"]) == _RELEASED:
            raise _release_already_released(release_id)
        member_rows = _release_site_rows(conn, release_id)
        # Refuse the whole release atomically if any site is already released:
        # no release/site change, no event, no audit entry.
        for site in member_rows:
            if str(site.get("release_state")) == _RELEASED:
                raise _site_already_released(site, release_id)

        released_at = datetime.now(UTC)
        updated = conn.execute(
            _UPDATE_RELEASE_RELEASED,
            (_RELEASED, released_at, release_id, _PENDING),
        )
        if _rowcount_of(updated) == 0:
            reloaded = _release_row(conn, release_id)
            if reloaded is not None and str(reloaded["state"]) == _RELEASED:
                raise _release_already_released(release_id)
            raise domain.state_conflict(
                f"release '{release_id}' changed concurrently; re-submit"
            )
        actor = audit.actor_for(current_caller())
        correlation_id = _correlation_id()
        for site in member_rows:
            site_id = str(site["id"])
            previous_state = str(site.get("release_state") or _UNRELEASED)
            site_updated = conn.execute(
                _UPDATE_SITE_RELEASE_STATE,
                (_RELEASED, site_id, previous_state),
            )
            if _rowcount_of(site_updated) == 0:
                reloaded_site = _site_row(conn, site_id)
                if (
                    reloaded_site is not None
                    and str(reloaded_site.get("release_state")) == _RELEASED
                ):
                    raise _site_already_released(reloaded_site, release_id)
                raise domain.state_conflict(
                    f"site '{_site_label(site)}' changed concurrently; re-submit"
                )
            audit.write_site_release_state_change(
                conn,
                site_id=site_id,
                previous_state=previous_state,
                new_state=_RELEASED,
                actor=actor,
                correlation_id=correlation_id,
            )
        row = _release_row(conn, release_id)
        if row is None:  # pragma: no cover — the row was just updated
            raise domain.not_found("release", release_id)
        updated_sites = _release_site_rows(conn, release_id)
        # Exactly one ReleaseStateChangeEvent (subject the release) and one
        # ProjectSiteStateChangeEvent per site — all in the same transaction.
        outbox_rows: list[Any] = [
            events.write_release_state_change_event(
                conn, row=row, member_site_rows=updated_sites
            )
        ]
        for site in updated_sites:
            outbox_rows.append(
                events.write_project_site_state_change_event(
                    conn,
                    site_id=str(site["id"]),
                    release_state=_RELEASED,
                    previous_release_state=_UNRELEASED,
                )
            )
        return row, updated_sites, outbox_rows

    row, member_rows, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.release_to_resource(row, member_rows, BASE_PATH))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; commands carry the gateway)
# --------------------------------------------------------------------------

list_rollout_group_handler = tmf_handler(
    list_rollout_group,
    handler_name="rolloutGroup.list",
    auth=auth_config(),
)
get_rollout_group_handler = tmf_handler(
    get_rollout_group,
    handler_name="rolloutGroup.get",
    auth=auth_config(),
)
create_rollout_group_handler = tmf_handler(
    create_rollout_group,
    idempotency=IdempotencySpec(required=True),
    handler_name="rolloutGroup.create",
    auth=auth_config(),
)
update_rollout_group_handler = tmf_handler(
    update_rollout_group,
    idempotency=IdempotencySpec(required=True),
    handler_name="rolloutGroup.update",
    auth=auth_config(),
)
assign_rollout_group_manager_handler = tmf_handler(
    assign_rollout_group_manager,
    idempotency=IdempotencySpec(required=True),
    handler_name="rolloutGroup.assignManager",
    auth=auth_config(),
)
assign_rollout_group_site_handler = tmf_handler(
    assign_rollout_group_site,
    idempotency=IdempotencySpec(required=True),
    handler_name="rolloutGroup.assignSite",
    auth=auth_config(),
)
remove_rollout_group_site_handler = tmf_handler(
    remove_rollout_group_site,
    idempotency=IdempotencySpec(required=True),
    handler_name="rolloutGroup.removeSite",
    auth=auth_config(),
)

#: add-project-hierarchy-model (task 2.2) — the release reads and commands.
#: The command handler names match the async command registry (task 2.5) so a
#: sync and an async submission of the same command share one principal-scoped
#: idempotency record.
list_release_handler = tmf_handler(
    list_release,
    handler_name="release.list",
    auth=auth_config(),
)
get_release_handler = tmf_handler(
    get_release,
    handler_name="release.get",
    auth=auth_config(),
)
create_release_handler = tmf_handler(
    create_release,
    idempotency=IdempotencySpec(required=True),
    handler_name="release.create",
    auth=auth_config(),
)
add_release_site_handler = tmf_handler(
    add_release_site,
    idempotency=IdempotencySpec(required=True),
    handler_name="release.addSite",
    auth=auth_config(),
)
remove_release_site_handler = tmf_handler(
    remove_release_site,
    idempotency=IdempotencySpec(required=True),
    handler_name="release.removeSite",
    auth=auth_config(),
)
release_release_handler = tmf_handler(
    release_release,
    idempotency=IdempotencySpec(required=True),
    handler_name="release.release",
    auth=auth_config(),
)
