"""Unit tests for the report domain logic (task 3.2 — design › D4/D5, Flow
4/5; threat-model R8).

The three roll-up scenarios' aggregation logic (lists with reason, clears on
recovery, empty when nothing at risk) incl. the multi-site order case, the
snapshot sections, and the scoping guarantee: **no aggregation path runs
without a scoping decision** — a row of another project never enters an
aggregation even when it reaches the function."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from project_management import reports

NOW = datetime(2027, 2, 10, 0, 0, tzinfo=UTC)
PROJECT = "proj-1"
OTHER = "proj-2"
SITE_A = "site-a"
SITE_B = "site-b"


def _site_row(
    site_id: str, project_id: str = PROJECT, code: str | None = None
) -> dict[str, Any]:
    return {
        "id": site_id,
        "customer_project_id": project_id,
        "site_code": code or site_id,
        "site_name": f"Site {site_id}",
        "rolled_up_status": "inProgress",
    }


def _milestone_row(
    milestone_id: str,
    *,
    project_id: str = PROJECT,
    order_id: str = "order-1",
    jeopardy: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": milestone_id,
        "customer_project_id": project_id,
        "order_project_id": order_id,
        "name": "Order completion",
        "due_date": datetime(2027, 3, 31, tzinfo=UTC),
        "state": "pending",
        "jeopardy": jeopardy,
        "jeopardy_reason": reason,
    }


def _order_site_row(order_id: str, site_id: str) -> dict[str, Any]:
    return {"order_project_id": order_id, "site_id": site_id}


# --------------------------------------------------------------------------
# Roll-up scenario 1 — lists milestones in jeopardy with reasons (D4)
# --------------------------------------------------------------------------


def test_rollup_lists_jeopardy_milestone_with_reason_under_its_site() -> None:
    """The spec's "Roll-up lists milestones in jeopardy with reasons": the
    summary lists ms-2 under site-a with a reason naming oi-9."""
    summary = reports.aggregate_jeopardy(
        project_id=PROJECT,
        milestone_rows=[
            _milestone_row("ms-2", jeopardy=True, reason="order item oi-9 in jeopardy"),
            _milestone_row("ms-1", jeopardy=False),
        ],
        order_site_rows=[_order_site_row("order-1", SITE_A)],
        site_rows=[_site_row(SITE_A), _site_row(SITE_B)],
    )
    assert summary.customerProjectId == PROJECT
    assert len(summary.bySite) == 1
    group = summary.bySite[0]
    assert group.siteId == SITE_A
    assert group.siteCode == SITE_A
    assert len(group.milestones) == 1
    assert group.milestones[0].id == "ms-2"
    assert group.milestones[0].jeopardyReason == "order item oi-9 in jeopardy"
    assert group.milestones[0].dueDate == datetime(2027, 3, 31, tzinfo=UTC)


def test_rollup_multi_site_order_lists_milestone_under_each_covered_site() -> None:
    """D4: an order spanning several sites lists its milestone under each
    covered site."""
    summary = reports.aggregate_jeopardy(
        project_id=PROJECT,
        milestone_rows=[
            _milestone_row("ms-2", jeopardy=True, reason="oi-9 in jeopardy")
        ],
        order_site_rows=[
            _order_site_row("order-1", SITE_A),
            _order_site_row("order-1", SITE_B),
        ],
        site_rows=[_site_row(SITE_A), _site_row(SITE_B)],
    )
    assert {group.siteId for group in summary.bySite} == {SITE_A, SITE_B}
    for group in summary.bySite:
        assert [m.id for m in group.milestones] == ["ms-2"]


# --------------------------------------------------------------------------
# Roll-up scenario 2 — clears on recovery
# --------------------------------------------------------------------------


def test_rollup_clears_when_milestone_jeopardy_clears() -> None:
    """The spec's "Roll-up clears on recovery": the aggregation reads current
    state — a recovered milestone simply drops out (no stored roll-up)."""
    rows = [_milestone_row("ms-2", jeopardy=False, reason=None)]
    summary = reports.aggregate_jeopardy(
        project_id=PROJECT,
        milestone_rows=rows,
        order_site_rows=[_order_site_row("order-1", SITE_A)],
        site_rows=[_site_row(SITE_A)],
    )
    assert summary.bySite == []


# --------------------------------------------------------------------------
# Roll-up scenario 3 — empty when nothing is at risk
# --------------------------------------------------------------------------


def test_rollup_empty_when_nothing_at_risk() -> None:
    """The spec's "Roll-up is empty when nothing is at risk"."""
    summary = reports.aggregate_jeopardy(
        project_id=PROJECT,
        milestone_rows=[_milestone_row("ms-1"), _milestone_row("ms-2")],
        order_site_rows=[_order_site_row("order-1", SITE_A)],
        site_rows=[_site_row(SITE_A)],
    )
    assert summary.bySite == []


# --------------------------------------------------------------------------
# Scoping (R8 — the decision happens before any aggregation)
# --------------------------------------------------------------------------


def test_no_aggregation_path_runs_without_a_scoping_decision() -> None:
    """A row of ANOTHER project never enters an aggregation, even when it
    reaches the function (defence in depth over the caller's scoped query):
    the roll-up, the open-RAID selection and the upcoming selection all
    scope to the requested project first."""
    foreign_milestone = _milestone_row(
        "ms-foreign", project_id=OTHER, order_id="order-x", jeopardy=True, reason="x"
    )
    summary = reports.aggregate_jeopardy(
        project_id=PROJECT,
        milestone_rows=[foreign_milestone],
        order_site_rows=[_order_site_row("order-x", "site-x")],
        site_rows=[_site_row("site-x", project_id=OTHER)],
    )
    assert summary.bySite == []

    foreign_ra = {
        "id": "ra-foreign",
        "customer_project_id": OTHER,
        "ra_type": "risk",
        "title": "Foreign risk",
        "owner": "pm-9",
        "status": "open",
        "due_date": None,
    }
    assert (
        reports.select_open_ra_items(project_id=PROJECT, ra_item_rows=[foreign_ra])
        == []
    )

    foreign_appt = {
        "id": "appt-foreign",
        "customer_project_id": OTHER,
        "site_id": None,
        "category": None,
        "status": "initialized",
        "valid_for_start": datetime(2027, 3, 1, tzinfo=UTC),
        "valid_for_end": datetime(2027, 3, 1, 11, 0, tzinfo=UTC),
    }
    assert (
        reports.select_upcoming_appointments(
            project_id=PROJECT, appointment_rows=[foreign_appt], now=NOW
        )
        == []
    )

    snapshot = reports.build_snapshot(
        project_id=PROJECT,
        project_row=None,
        site_rows=[_site_row("site-x", project_id=OTHER)],
        milestone_rows=[foreign_milestone],
        order_site_rows=[_order_site_row("order-x", "site-x")],
        ra_item_rows=[foreign_ra],
        appointment_rows=[foreign_appt],
        now=NOW,
    )
    assert snapshot.sites == []
    assert snapshot.milestones == []
    assert snapshot.openRaItems == []
    assert snapshot.upcomingAppointments == []
    assert snapshot.jeopardySummary is not None
    assert snapshot.jeopardySummary.bySite == []


# --------------------------------------------------------------------------
# Snapshot sections (D5)
# --------------------------------------------------------------------------


def _ra_row(
    ra_id: str, *, project_id: str = PROJECT, status: str = "open"
) -> dict[str, Any]:
    return {
        "id": ra_id,
        "customer_project_id": project_id,
        "ra_type": "risk",
        "title": f"Risk {ra_id}",
        "owner": "pm-1",
        "status": status,
        "due_date": None,
    }


def _appointment_row(
    appt_id: str,
    *,
    project_id: str = PROJECT,
    status: str = "initialized",
    start: datetime,
    end: datetime,
    site_id: str | uuid.UUID | None = SITE_A,
) -> dict[str, Any]:
    return {
        "id": appt_id,
        "customer_project_id": project_id,
        "site_id": site_id,
        "category": "siteSurvey",
        "status": status,
        "valid_for_start": start,
        "valid_for_end": end,
    }


def test_snapshot_sections_reflect_current_state() -> None:
    """The spec's "Report reflects current state": the snapshot shows the
    sites with their rolled-up status, the milestone flagged in jeopardy,
    the jeopardy roll-up, the open RAID item and the upcoming appointment
    with its window."""
    snapshot = reports.build_snapshot(
        project_id=PROJECT,
        project_row={
            "id": PROJECT,
            "customer_external_id": "c-1",
            "name": "Acme rollout",
            "state": "active",
        },
        site_rows=[
            {**_site_row(SITE_A), "rolled_up_status": "completed"},
            {**_site_row(SITE_B), "rolled_up_status": "inProgress"},
        ],
        milestone_rows=[
            _milestone_row("ms-2", jeopardy=True, reason="order item oi-9 in jeopardy")
        ],
        order_site_rows=[_order_site_row("order-1", SITE_A)],
        ra_item_rows=[
            _ra_row("ra-1", status="open"),
            _ra_row("ra-2", status="inProgress"),
            _ra_row("ra-3", status="closed"),  # not open — excluded
        ],
        appointment_rows=[
            _appointment_row(
                "appt-1",
                start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
                end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
            ),
            _appointment_row(  # terminal — never upcoming
                "appt-2",
                status="cancelled",
                start=datetime(2027, 2, 13, 9, 0, tzinfo=UTC),
                end=datetime(2027, 2, 13, 11, 0, tzinfo=UTC),
            ),
            _appointment_row(  # window already ended — not upcoming
                "appt-3",
                start=datetime(2027, 2, 9, 9, 0, tzinfo=UTC),
                end=datetime(2027, 2, 9, 11, 0, tzinfo=UTC),
            ),
        ],
        now=NOW,
    )

    # Project health.
    assert snapshot.project is not None
    assert snapshot.project.id == PROJECT
    assert snapshot.project.name == "Acme rollout"
    assert snapshot.project.state == "active"

    # Per-site progress.
    assert [(s.id, s.rolledUpStatus) for s in snapshot.sites] == [
        (SITE_A, "completed"),
        (SITE_B, "inProgress"),
    ]

    # Milestones — the jeopardy flag and reason ride along.
    assert len(snapshot.milestones) == 1
    assert snapshot.milestones[0].jeopardy is True
    assert snapshot.milestones[0].jeopardyReason == "order item oi-9 in jeopardy"

    # The jeopardy roll-up is embedded.
    assert snapshot.jeopardySummary is not None
    assert [g.siteId for g in snapshot.jeopardySummary.bySite] == [SITE_A]

    # Open RAID items only (closed excluded).
    assert [r.id for r in snapshot.openRaItems] == ["ra-1", "ra-2"]

    # Upcoming appointments: the future initialized one, with its window;
    # the cancelled and the ended-window ones are excluded.
    assert [a.id for a in snapshot.upcomingAppointments] == ["appt-1"]
    window = snapshot.upcomingAppointments[0].validFor
    assert window is not None
    assert window.start == datetime(2027, 2, 12, 9, 0, tzinfo=UTC)
    assert window.end == datetime(2027, 2, 12, 11, 0, tzinfo=UTC)


def test_upcoming_appointments_ordered_by_window_start() -> None:
    """The upcoming selection orders by window start (the typed sort column)."""
    rows = [
        _appointment_row(
            "appt-late",
            start=datetime(2027, 2, 15, 9, 0, tzinfo=UTC),
            end=datetime(2027, 2, 15, 11, 0, tzinfo=UTC),
        ),
        _appointment_row(
            "appt-early",
            status="confirmed",
            start=datetime(2027, 2, 11, 9, 0, tzinfo=UTC),
            end=datetime(2027, 2, 11, 11, 0, tzinfo=UTC),
        ),
    ]
    selected = reports.select_upcoming_appointments(
        project_id=PROJECT, appointment_rows=rows, now=NOW
    )
    assert [a.id for a in selected] == ["appt-early", "appt-late"]


def test_upcoming_appointments_coerce_uuid_typed_site_ids() -> None:
    """PM-DEFECT-4 (board m-0980): DSQL/psycopg returns the ``uuid`` column
    ``project_appointment.site_id`` as a ``UUID`` object, while the snapshot
    model's ``siteId`` is a ``str`` field — the row→model boundary must
    coerce it (``str(...)``) like every other reference field, or report
    generation 400s for any project with an upcoming appointment. The rows
    here carry UUID-typed ids exactly as the real driver returns them; the
    pre-fix code raised ``ValidationError('Input should be a valid string')``
    on them."""
    site_uuid = uuid.UUID("8e683bbd-1111-2222-3333-444444444444")
    rows = [
        _appointment_row(
            "appt-uuid",
            start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
            end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
            site_id=site_uuid,
        ),
        _appointment_row(  # no site — stays None
            "appt-no-site",
            start=datetime(2027, 2, 13, 9, 0, tzinfo=UTC),
            end=datetime(2027, 2, 13, 11, 0, tzinfo=UTC),
            site_id=None,
        ),
    ]
    selected = reports.select_upcoming_appointments(
        project_id=PROJECT, appointment_rows=rows, now=NOW
    )
    assert [a.siteId for a in selected] == [str(site_uuid), None]


def test_snapshot_builds_from_uuid_typed_rows() -> None:
    """The whole snapshot validates when the projection rows carry
    UUID-typed ids (the shape the DSQL connector actually returns) — the
    report generation path must not 400 on real driver output."""
    project_uuid = uuid.UUID("aaaaaaaa-1111-2222-3333-444444444444")
    site_uuid = uuid.UUID("8e683bbd-1111-2222-3333-444444444444")
    snapshot = reports.build_snapshot(
        project_id=str(project_uuid),
        project_row={
            "id": project_uuid,
            "name": "Acme rollout",
            "state": "active",
        },
        site_rows=[
            {**_site_row(str(site_uuid), project_id=str(project_uuid)), "id": site_uuid}
        ],
        milestone_rows=[],
        order_site_rows=[
            {"order_project_id": "order-1", "site_id": site_uuid},
        ],
        ra_item_rows=[],
        appointment_rows=[
            _appointment_row(
                "appt-1",
                project_id=str(project_uuid),
                start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
                end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
                site_id=site_uuid,
            ),
        ],
        now=NOW,
    )
    assert snapshot.upcomingAppointments[0].siteId == str(site_uuid)
    assert snapshot.sites[0].id == str(site_uuid)
    assert snapshot.project is not None
    assert snapshot.project.id == str(project_uuid)


def test_snapshot_without_project_row_has_no_project_section() -> None:
    """A missing project row yields a snapshot without the project section
    (the other sections still scope and aggregate)."""
    snapshot = reports.build_snapshot(
        project_id=PROJECT,
        project_row=None,
        site_rows=[],
        milestone_rows=[],
        order_site_rows=[],
        ra_item_rows=[],
        appointment_rows=[],
        now=NOW,
    )
    assert snapshot.project is None
    assert snapshot.sites == []
    assert snapshot.jeopardySummary is not None
    assert snapshot.jeopardySummary.bySite == []
