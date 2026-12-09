"""The report domain logic (design › D4/D5, Flow 4/5 — task 3.2): the
jeopardy roll-up aggregation and the status-report snapshot assembly as
**pure** functions over projection rows — no I/O, no clock.

The rules:

- **Jeopardy roll-up (D4 — read-time aggregation, no stored roll-up):** every
  milestone of the **requested project only** (R8) in jeopardy is listed with
  its reason, grouped by the site(s) its underlying order covers
  (``project_order_site``); an order spanning several sites lists the
  milestone under **each** covered site. Entries clear automatically when
  the milestone's jeopardy clears — the aggregation reads current state.
- **Scoping decision first (R8):** every aggregation entry point takes the
  requested ``project_id`` and filters the rows to it **before** any
  aggregation — the caller's queries are already scoped to the project, and
  the pure functions re-assert the scoping as defence in depth (a row of
  another project never enters an aggregation, even if it reaches the
  function). There is no aggregation path that runs without a scoping
  decision.
- **Snapshot (D5):** the report body = project health, per-site progress,
  milestones, the jeopardy roll-up, **open** RAID items (``open`` /
  ``inProgress`` — ``closed`` items are not open) and **upcoming**
  appointments (non-terminal status, window not yet ended, ordered by window
  start). The snapshot is immutable once stored (the handler inserts it as
  ``jsonb``; regenerating produces a new instance).

The row shapes are the repository's snake_case projection rows; the output
is the contract's typed read model (:class:`StatusReportSnapshot` /
:class:`JeopardySummary`) — the Portal (#22–23) and the future
project-status agent (#13) consume it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from project_management.models import (
    JeopardyMilestone,
    JeopardySiteGroup,
    JeopardySummary,
    SnapshotMilestone,
    SnapshotProject,
    SnapshotRaItem,
    SnapshotSite,
    SnapshotUpcomingAppointment,
    StatusReportSnapshot,
    TimePeriod,
)

__all__ = [
    "OPEN_RA_STATUSES",
    "UPCOMING_APPOINTMENT_STATUSES",
    "aggregate_jeopardy",
    "build_snapshot",
    "select_open_ra_items",
    "select_upcoming_appointments",
]

#: The RAID statuses that count as **open** (the contract's
#: ``SnapshotRaItem.status`` literal — ``closed`` items are not open).
OPEN_RA_STATUSES = frozenset({"open", "inProgress"})

#: The non-terminal appointment statuses of the upcoming selection (the
#: terminal states ``completed``/``failed``/``cancelled`` never appear as
#: upcoming — the spec's cancellation scenario).
UPCOMING_APPOINTMENT_STATUSES = frozenset({"initialized", "confirmed"})


# --------------------------------------------------------------------------
# Scoping (R8 — the decision happens before any aggregation)
# --------------------------------------------------------------------------


def _scoped(rows: Sequence[dict[str, Any]], project_id: str) -> list[dict[str, Any]]:
    """The rows of the **requested project only** (R8). The caller's queries
    are scoped to the project; this re-asserts the scoping so no aggregation
    path can run over another project's rows even if they reach the
    function."""
    return [row for row in rows if str(row.get("customer_project_id")) == project_id]


# --------------------------------------------------------------------------
# Jeopardy roll-up (D4 — read-time aggregation)
# --------------------------------------------------------------------------


def aggregate_jeopardy(
    *,
    project_id: str,
    milestone_rows: Sequence[dict[str, Any]],
    order_site_rows: Sequence[dict[str, Any]],
    site_rows: Sequence[dict[str, Any]],
) -> JeopardySummary:
    """The jeopardy roll-up: every milestone of the requested project in
    jeopardy, listed with its reason under **every site its underlying order
    covers** (a multi-site order lists the milestone under each covered
    site). Entries clear when the milestone's jeopardy clears — this reads
    current state (no stored roll-up). Sites without a milestone in jeopardy
    do not appear; the summary is empty when nothing is at risk.

    ``milestone_rows`` / ``order_site_rows`` / ``site_rows`` are the
    repository's projection rows (``project_milestone``,
    ``project_order_site``, ``project_site``) — already scoped to the
    project by the caller's queries; :func:`_scoped` re-asserts the scoping.
    """
    scoped_milestones = _scoped(milestone_rows, project_id)
    scoped_sites = _scoped(site_rows, project_id)
    site_by_id = {str(row["id"]): row for row in scoped_sites}

    # The order → covered-site mapping (a multi-site order maps to several).
    sites_by_order: dict[str, list[str]] = {}
    for row in order_site_rows:
        order_id = str(row.get("order_project_id"))
        sites_by_order.setdefault(order_id, []).append(str(row.get("site_id")))

    # Group the in-jeopardy milestones by covered site (multi-site orders
    # list the milestone under each covered site).
    groups: dict[str, list[JeopardyMilestone]] = {}
    for row in scoped_milestones:
        if not row.get("jeopardy"):
            continue  # recovered — the entry clears (read-time aggregation)
        milestone = JeopardyMilestone(
            id=str(row["id"]),
            name=row.get("name"),
            jeopardyReason=str(row.get("jeopardy_reason") or "jeopardy"),
            dueDate=row.get("due_date"),
        )
        covered = sites_by_order.get(str(row.get("order_project_id")), [])
        if covered:
            for site_id in covered:
                groups.setdefault(site_id, []).append(milestone)
        else:
            # A jeopardy milestone whose order covers no registered site is
            # still at risk — group it under the project's first site when
            # there is exactly one, else drop it from the site grouping (it
            # remains visible in the snapshot's milestone section).
            if len(scoped_sites) == 1:
                groups.setdefault(str(scoped_sites[0]["id"]), []).append(milestone)

    by_site = [
        JeopardySiteGroup(
            siteId=site_id,
            siteCode=str(site_by_id[site_id].get("site_code") or site_id),
            siteName=site_by_id[site_id].get("site_name"),
            milestones=milestones,
        )
        for site_id, milestones in groups.items()
        if site_id in site_by_id
    ]
    return JeopardySummary(customerProjectId=project_id, bySite=by_site)


# --------------------------------------------------------------------------
# Snapshot sections (D5)
# --------------------------------------------------------------------------


def select_open_ra_items(
    *, project_id: str, ra_item_rows: Sequence[dict[str, Any]]
) -> list[SnapshotRaItem]:
    """The **open** RAID items of the project (``open`` / ``inProgress`` —
    ``closed`` items are not open), scoped to the requested project (R8)."""
    return [
        SnapshotRaItem(
            id=str(row["id"]),
            raType=row.get("ra_type"),
            title=row.get("title"),
            owner=row.get("owner"),
            status=row.get("status"),
            dueDate=row.get("due_date"),
        )
        for row in _scoped(ra_item_rows, project_id)
        if row.get("status") in OPEN_RA_STATUSES
    ]


def select_upcoming_appointments(
    *,
    project_id: str,
    appointment_rows: Sequence[dict[str, Any]],
    now: datetime,
) -> list[SnapshotUpcomingAppointment]:
    """The **upcoming** appointments of the project: non-terminal status,
    window not yet ended (``valid_for_end >= now``), ordered by window start
    (the typed sort column). Terminal appointments (cancelled/completed/
    failed) never appear as upcoming (the spec's cancellation scenario)."""
    upcoming = [
        row
        for row in _scoped(appointment_rows, project_id)
        if row.get("status") in UPCOMING_APPOINTMENT_STATUSES
        and row.get("valid_for_end") is not None
        and row["valid_for_end"] >= now
    ]
    upcoming.sort(key=lambda row: row.get("valid_for_start") or datetime.min)
    return [
        SnapshotUpcomingAppointment(
            id=str(row["id"]),
            siteId=row.get("site_id"),
            category=row.get("category"),
            status=row.get("status"),
            validFor=TimePeriod(start=row["valid_for_start"], end=row["valid_for_end"]),
        )
        for row in upcoming
    ]


# --------------------------------------------------------------------------
# Snapshot assembly (D5 — the report body)
# --------------------------------------------------------------------------


def build_snapshot(
    *,
    project_id: str,
    project_row: dict[str, Any] | None,
    site_rows: Sequence[dict[str, Any]],
    milestone_rows: Sequence[dict[str, Any]],
    order_site_rows: Sequence[dict[str, Any]],
    ra_item_rows: Sequence[dict[str, Any]],
    appointment_rows: Sequence[dict[str, Any]],
    now: datetime,
) -> StatusReportSnapshot:
    """Assemble the immutable report snapshot: project health, per-site
    progress, milestones, the jeopardy roll-up, open RAID items and upcoming
    appointments — every section scoped to the **requested project** (R8 —
    the scoping decision happens before any aggregation; the caller's reads
    are project-scoped and :func:`_scoped` re-asserts it)."""
    scoped_sites = _scoped(site_rows, project_id)
    scoped_milestones = _scoped(milestone_rows, project_id)
    return StatusReportSnapshot(
        project=(
            SnapshotProject(
                id=str(project_row["id"]),
                name=project_row.get("name"),
                state=project_row.get("state"),
            )
            if project_row is not None
            else None
        ),
        sites=[
            SnapshotSite(
                id=str(row["id"]),
                siteCode=row.get("site_code"),
                siteName=row.get("site_name"),
                rolledUpStatus=row.get("rolled_up_status"),
            )
            for row in scoped_sites
        ],
        milestones=[
            SnapshotMilestone(
                id=str(row["id"]),
                name=row.get("name"),
                dueDate=row.get("due_date"),
                state=row.get("state"),
                jeopardy=row.get("jeopardy"),
                jeopardyReason=row.get("jeopardy_reason"),
            )
            for row in scoped_milestones
        ],
        jeopardySummary=aggregate_jeopardy(
            project_id=project_id,
            milestone_rows=milestone_rows,
            order_site_rows=order_site_rows,
            site_rows=site_rows,
        ),
        openRaItems=select_open_ra_items(
            project_id=project_id, ra_item_rows=ra_item_rows
        ),
        upcomingAppointments=select_upcoming_appointments(
            project_id=project_id, appointment_rows=appointment_rows, now=now
        ),
    )
