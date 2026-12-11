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

The command handlers (task 4.4) sit at the bottom of this module:
``generate_status_report`` (one transaction: bounded project-scoped reads →
immutable instance insert) and ``export_status_report`` (render via the 3.3
renderer → server-generated S3 key → presigned URL, 15-minute TTL). Both
are the **one domain service** the REST router and the async command
consumer (:mod:`project_management.commands`) share (D6).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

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
from pydantic import ValidationError

from project_management import deps, domain, events, pdf, reads, repository
from project_management.config import (
    BASE_PATH,
    auth_config,
    documents_bucket_name,
    report_download_ttl_seconds,
)
from project_management.models import (
    JeopardyMilestone,
    JeopardySiteGroup,
    JeopardySummary,
    SnapshotMilestone,
    SnapshotProject,
    SnapshotRaItem,
    SnapshotSite,
    SnapshotUpcomingAppointment,
    StatusReportCreate,
    StatusReportExportResult,
    StatusReportSnapshot,
    TimePeriod,
)

__all__ = [
    "OPEN_RA_STATUSES",
    "UPCOMING_APPOINTMENT_STATUSES",
    "aggregate_jeopardy",
    "build_snapshot",
    "export_status_report",
    "export_status_report_handler",
    "generate_status_report",
    "generate_status_report_handler",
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
            # The DSQL connector returns the uuid column as a UUID object —
            # coerce like every other reference field (events.py does the
            # same); PM-DEFECT-4 (m-0980): passing the UUID through 400s
            # report generation for any project with an upcoming appointment.
            siteId=str(row["site_id"]) if row.get("site_id") else None,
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


# --------------------------------------------------------------------------
# Command handlers (task 4.4 — design D5/Flow 4; D6 shared core)
# --------------------------------------------------------------------------

#: The S3 key prefix of the exported reports (design §6 — the key is
#: server-generated from UUID-validated ids; a caller cannot influence it,
#: R6).
_EXPORT_KEY_PREFIX = "project-reports"


def _actor() -> str:
    """The authenticated principal's verified ``sub`` — ``created_by`` (R3:
    server-side, never from a payload). Fail closed: a missing principal is
    a 401."""
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def generate_status_report(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/statusReport`` — generate an
    immutable report instance (D5).

    One transaction: bounded reads of the project's **own** projections
    (scoped to the requested project before any aggregation, R8) → insert
    the immutable instance row (``snapshot`` jsonb + ``generated_at``).
    Regenerating produces a **new** instance and never mutates an old one.
    The per-item ``readProjectData`` decision precedes any read (R8)."""
    if request.json is None:
        raise domain.invalid_input("a statusReport body is required")
    try:
        body = StatusReportCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    project_id = body.customerProjectId

    project = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if project is None:
        raise domain.not_found("customer project", project_id)
    # The scoping decision happens BEFORE any aggregation query (R8).
    reads.authorize_item(project_id, str(project["customer_external_id"]))

    report_id = str(uuid.uuid4())
    actor = _actor()

    def work(conn: Any) -> dict[str, Any]:
        now = datetime.now(UTC)
        rows = repository.report_projection_rows(conn, project_id=project_id, now=now)
        snapshot = build_snapshot(
            project_id=project_id,
            project_row=rows["project_row"],
            site_rows=rows["site_rows"],
            milestone_rows=rows["milestone_rows"],
            order_site_rows=rows["order_site_rows"],
            ra_item_rows=rows["ra_item_rows"],
            appointment_rows=rows["appointment_rows"],
            now=now,
        )
        return repository.insert_status_report(
            conn,
            report_id=report_id,
            project_id=project_id,
            generated_at=now,
            snapshot=snapshot.model_dump(mode="json"),
            created_by=actor,
        )

    row = db.transaction(work, provider=deps.get_provider())
    resource = events.status_report_to_resource(row, BASE_PATH)
    return TmfResponse(
        201, resource, headers={"Location": f"{BASE_PATH}/statusReport/{report_id}"}
    )


def export_status_report(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/statusReport/{id}/export`` —
    render the recorded instance's snapshot to a PDF and offer a presigned
    download (D5, ADR-0019).

    The key is **server-generated** from UUID-validated ids
    (``project-reports/{projectId}/{reportId}.pdf`` — R6); the presigned GET
    URL (15-minute TTL, single object) is generated **only after** the
    per-item ``readProjectData`` decision and appears **only in the response
    body** — structured logs carry the report id, never the URL (R5).
    Re-export is effect-free via the conditional ``export_key`` set. A
    render failure propagates as :class:`~project_management.pdf.PdfRenderError`
    — the handler factory contains it as a TMF 500 with no internal detail
    (§9); an S3 failure maps via ``map_exception`` (throttling → 503, else
    the contained 500)."""
    report_id = str(reads.uuid_or_404(reads.path_id(request, "statusReport")))
    row = db.transaction(
        lambda conn: repository.get_status_report_by_id(conn, report_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("status report", report_id)

    def work(conn: Any) -> str | None:
        return reads._project_customer(conn, str(row["customer_project_id"]))

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:
        raise domain.not_found("customer project", str(row["customer_project_id"]))
    # The decision precedes the render and the presign (R5).
    reads.authorize_item(report_id, customer)

    # R6: both ids are UUID-validated BEFORE the key is constructed — a
    # crafted id can never influence the object key.
    try:
        project_uuid = uuid.UUID(str(row["customer_project_id"]))
        report_uuid = uuid.UUID(report_id)
    except ValueError:
        # Server-side data inconsistency (a non-UUID id in the row) — a
        # contained 500, never a key built from unvalidated input.
        raise RuntimeError("report export ids must be UUIDs") from None
    export_key = f"{_EXPORT_KEY_PREFIX}/{project_uuid}/{report_uuid}.pdf"

    snapshot = StatusReportSnapshot.model_validate(row["snapshot"])
    pdf_bytes = pdf.render_status_report(snapshot)

    bucket = documents_bucket_name()
    s3 = deps.get_s3()
    s3.put_object(
        Bucket=bucket, Key=export_key, Body=pdf_bytes, ContentType="application/pdf"
    )
    ttl = report_download_ttl_seconds()
    download_url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": export_key}, ExpiresIn=ttl
    )
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl)

    # The conditional export-key set — effect-free by construction (the
    # first export sets the key; a re-export matches the same
    # server-generated key; a different key never overwrites).
    def set_key(conn: Any) -> bool:
        return repository.set_report_export_key(
            conn, report_id=report_id, export_key=export_key
        )

    db.transaction(set_key, provider=deps.get_provider())

    # R5: the URL appears only in the response body — the structured log
    # carries the report id, never the URL.
    result = StatusReportExportResult(
        reportId=report_id,
        format="application/pdf",
        downloadUrl=download_url,
        expiresAt=expires_at,
    )
    return TmfResponse(200, result.model_dump(mode="json"))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; generation carries the
# gateway — export is effect-free and carries none)
# --------------------------------------------------------------------------

generate_status_report_handler = tmf_handler(
    generate_status_report,
    idempotency=IdempotencySpec(required=True),
    handler_name="statusReport.generate",
    auth=auth_config(),
)
export_status_report_handler = tmf_handler(
    export_status_report, handler_name="statusReport.export", auth=auth_config()
)
