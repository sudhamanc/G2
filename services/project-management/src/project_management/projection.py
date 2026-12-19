"""The event-fed projection (design §3 — tasks 6.1–6.3).

Three idempotent work functions, each in **one DSQL transaction**, with the
outbox rows **returned by the work function** and published only after
commit (an aborted attempt's rows roll back with the transaction and are
never published twice — T9):

- :func:`ensure_project` (Flow 1) — the find-or-create: read the **current**
  order from product-ordering (the event is a trigger, not a data source —
  ADR-0015/T5), resolve the customer from the order's ``relatedParty``
  (role ``customer``) **through party-account** ``resolveReferenceByExternalId``
  (D12 — the relatedParty id is an unvalidated external reference; the
  resolved ``Customer``'s canonical ``externalId`` + ``name`` attribute the
  project; an unresolvable customer is transient → redelivery → DLQ, never a
  phantom project), find-or-create the customer's active ``orderFeed``
  project (D2), register the order's sites from ``place[]`` deduplicated by
  ``(project, site_code)`` (D6), link the order + one ``project_order_item``
  row per item with ``state`` mirroring the order state (D4), derive the
  milestone (``due_date = requestedCompletionDate``, D7) and append
  ``CustomerProjectCreateEvent`` / ``MilestoneStateChangeEvent`` **only for
  new rows**. A redelivered or out-of-order event observes the committed
  state and changes nothing.
- :func:`refresh_rollup` (Flow 2) — update the order state + its item rows,
  recompute each affected site's ``rolledUpStatus`` (cancelled items shown
  as cancelled and **excluded from the active roll-up**), re-evaluate the
  milestone (``achieved`` when all its order's items are in a final
  successful state — D7) and append ``MilestoneStateChangeEvent`` **only
  when the state actually changed**.
- :func:`apply_jeopardy` (Flow 3, the forward seam) — validate the pinned
  payload shape **before applying** (T6), set the order item's
  ``jeopardy``/``jeopardy_reason`` and **recompute the milestone's jeopardy
  from the projection rows** (any underlying item in jeopardy → milestone in
  jeopardy with the reason naming only the item id; all recovered → clears)
  — never trust a raw signal. Inert until orchestration (skeleton #6)
  publishes a real producer; the test suite seeds the signal directly (D5).

**Lost races** (23505 on the partial unique index / the unique constraints):
real DSQL aborts the transaction, so the violation propagates to the
transaction boundary, which rolls back and retries — bounded at 3 attempts
(:func:`run_transaction`); the retry's SELECT-first find-or-create observes
the committed winner (idempotent). Serialization conflicts (40001/OC000)
retry inside :func:`galaxy_common.db.transaction` itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import psycopg
import psycopg.errors
from galaxy_common import db
from galaxy_common.audit import ActorType
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import audit, deps, domain, events, repository
from project_management.config import BASE_PATH
from project_management.domain import assignment as assignment_domain
from project_management.domain import checklists as checklists_domain

__all__ = [
    "apply_jeopardy",
    "ensure_project",
    "refresh_rollup",
    "run_transaction",
    "write_site",
]

logger = logging.getLogger(__name__)

#: Bounded lost-race retry (design §2 OCC table): the violation propagates to
#: the transaction boundary → rollback → retry re-reads the committed winner.
_LOST_RACE_MAX_ATTEMPTS = 3

#: The milestone name (one milestone per order — D7).
_MILESTONE_NAME = "Order completion"

#: The site columns the site-writer seam audits, mapped to the audit value-map
#: field names (camelCase — the projection's audit convention).
_SITE_AUDIT_FIELDS: dict[str, str] = {
    "site_code": "siteCode",
    "site_name": "siteName",
    "place_ref": "placeRef",
}


def _correlation_id() -> str:
    """The correlation id of the current context (the consumer sets it via
    ``use_correlation`` before the projection runs); empty when a unit test
    calls the projection directly with no context."""
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _audit_iso(value: Any) -> Any:
    """A JSON-safe rendering for an audit value map: a ``datetime`` (the
    timestamptz read shape) becomes its ISO string; anything else passes
    through (the audit writer ``json.dumps`` the maps)."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _norm_dt(value: Any) -> datetime | None:
    """Normalize a due-date value (an ISO string or a ``datetime``) to a
    tz-aware UTC ``datetime`` for a safe ``!=`` comparison; ``None`` when the
    value is neither."""
    parsed: datetime | None
    if isinstance(value, str):
        parsed = _parse_datetime(value)
    elif isinstance(value, datetime):
        parsed = value
    else:
        parsed = None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def run_transaction[T](
    work: Callable[[Executor], T], *, provider: ConnectionProvider | None = None
) -> T:
    """``db.transaction`` with the bounded **lost-race** retry on top.

    Serialization conflicts (40001/OC000) retry inside
    :func:`galaxy_common.db.transaction`; a ``UniqueViolation`` (23505) on
    the partial unique index / the unique constraints aborts the transaction
    and is retried here (bounded: 3 attempts) — the retry's SELECT-first
    find-or-create observes the committed winner (idempotent). Exhaustion
    propagates (the caller maps it: API → 503, consumer → redelivery).
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return db.transaction(work, provider=provider)
        except psycopg.errors.UniqueViolation:
            if attempt >= _LOST_RACE_MAX_ATTEMPTS:
                raise
            logger.info(
                "lost race on a unique constraint; retrying to join the winner",
                extra={"attempt": attempt},
            )


# --------------------------------------------------------------------------
# Order-resource parsing (the event is a trigger — the data is the read-back)
# --------------------------------------------------------------------------


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _customer_reference(order_resource: dict[str, Any]) -> str:
    """The customer external id the order carries in its ``relatedParty``
    (role ``customer`` → ``partyOrPartyRole.id``) — the reference to resolve
    through party-account (design §3 step 2, D12). The id itself is an
    **unvalidated external reference**; it is never used as the project's
    customer key without resolution. An order with no resolvable customer
    reference is a **transient** failure (raise → redelivery → DLQ); it never
    blocks order acceptance (the consumer is asynchronous)."""
    for entry in order_resource.get("relatedParty") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("role") != "customer":
            continue
        ref = entry.get("partyOrPartyRole")
        if not isinstance(ref, dict):
            continue
        external_id = ref.get("id")
        if isinstance(external_id, str) and external_id:
            return external_id
    raise TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="CustomerUnresolvable",
        message="the order carries no resolvable customer reference",
    )


def _order_state(order_resource: dict[str, Any]) -> str:
    state = order_resource.get("state")
    if not isinstance(state, str) or not state:
        # A malformed order read-back is permanent (redelivery cannot fix it).
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="the product order carries no state",
        )
    return state


def _site_entries(order_resource: dict[str, Any]) -> list[dict[str, Any]]:
    """The order's sites from ``place[]`` (D6): ``site_code`` is
    ``place[].code`` falling back to the place name; entries with neither are
    skipped (they name no site). ``place_ref`` is the opaque TMF place
    snapshot (jsonb, never filtered on)."""
    entries: list[dict[str, Any]] = []
    for place in order_resource.get("place") or []:
        if not isinstance(place, dict):
            continue
        code = place.get("code")
        name = place.get("name")
        site_code = code if isinstance(code, str) and code else None
        if site_code is None and isinstance(name, str) and name:
            site_code = name
        if site_code is None:
            continue
        site_name = name if isinstance(name, str) and name else site_code
        entries.append(
            {"site_code": site_code, "site_name": site_name, "place_ref": place}
        )
    return entries


def _order_item_ids(order_resource: dict[str, Any]) -> list[str]:
    """The order's item ids (``productOrderItem[].id``; entries without an id
    are skipped — they name no item)."""
    ids: list[str] = []
    for item in order_resource.get("productOrderItem") or []:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            ids.append(item_id)
    return ids


# --------------------------------------------------------------------------
# Flow 1 — ensure_project (the idempotent find-or-create)
# --------------------------------------------------------------------------


def ensure_project(order_id: str) -> list[OutboxRow]:
    """The event-fed find-or-create (design §3 Flow 1). Returns the outbox
    rows written by the transaction (published post-commit; empty when the
    event observed the committed state and changed nothing)."""
    # The event is a trigger, not a data source (ADR-0015): read the CURRENT
    # order over M2M before any write (T5). A 404 is permanent (the order no
    # longer exists); a 5xx/timeout is transient (→ redelivery → DLQ).
    order_resource = deps.get_order_client().get_order(order_id)
    # Resolve the customer through party-account (D12 — the authoritative
    # registry + the PM-assignment key): the order's relatedParty id is an
    # unvalidated external reference; the resolved Customer's canonical
    # externalId + name attribute the project. A 404/409/5xx/timeout is
    # transient (→ redelivery → DLQ) — never a phantom project.
    customer_reference = _customer_reference(order_resource)
    customer_external_id, customer_name = deps.get_party_client().resolve_customer(
        customer_reference
    )
    order_state = _order_state(order_resource)
    requested_completion = _parse_datetime(
        order_resource.get("requestedCompletionDate")
    )
    sites = _site_entries(order_resource)
    item_ids = _order_item_ids(order_resource)
    project_name = customer_name or f"Customer project {customer_external_id}"
    # The event-fed projection path has no JWT: the actor is the component
    # (``system``) and the correlation id is the consumer's (design ›
    # Workflows 7; threat-model T-5 — never anonymous).
    actor = audit.system_actor()
    correlation_id = _correlation_id()
    # add-pm-assignment-and-checklists (task 8.1): populated by ``work`` when
    # this call **created** the project — the checklist instantiation runs in
    # the creation transaction and the fail-safe rule evaluation runs after it
    # commits (creation is safe; assignment never blocks it).
    created: dict[str, Any] = {}

    def work(conn: Executor) -> list[OutboxRow]:
        project, project_created = repository.find_or_create_orderfeed_project(
            conn, customer_external_id=customer_external_id, name=project_name
        )
        project_id = str(project["id"])
        if project_created:
            # Instantiate the handoff + closure checklists **in the creation
            # transaction** (default templates; the order-feed path has no
            # explicit selection). A redelivered event observes the committed
            # instance (idempotent — the unique index M17).
            created["project_id"] = project_id
            checklists_domain.instantiate_checklists(conn, project_id=project_id)

        # Register the order's sites (D6) — find-or-create by
        # (project, site_code), then link the order once it exists. A newly
        # registered site carries one ``create`` audit entry (system actor).
        site_ids: list[str] = []
        for entry in sites:
            site, site_created = repository.find_or_create_site(
                conn,
                project_id=project_id,
                site_code=entry["site_code"],
                site_name=entry["site_name"],
                place_ref=entry["place_ref"],
            )
            site_id = str(site["id"])
            site_ids.append(site_id)
            if site_created:
                audit.write(
                    conn,
                    entity_type="projectSite",
                    entity_id=site_id,
                    action="create",
                    actor=actor,
                    correlation_id=correlation_id,
                    new_values={
                        "siteCode": entry["site_code"],
                        "siteName": entry["site_name"],
                        "rolledUpStatus": site.get("rolled_up_status"),
                    },
                )

        order, _ = repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=order_id,
            order_state=order_state,
            requested_completion_date=requested_completion,
        )
        order_row_id = str(order["id"])
        for site_id in site_ids:
            repository.link_order_site(
                conn, order_project_id=order_row_id, site_id=site_id
            )

        # One projection row per order item, state mirroring the order state
        # (D4 — updated in the same transaction as the order state change).
        for item_id in item_ids:
            repository.find_or_create_order_item(
                conn,
                order_project_id=order_row_id,
                order_item_id=item_id,
                state=order_state,
            )

        # Recompute the roll-up of every affected site (the per-site view is
        # current from the first trigger — no manual curation).
        for site_id in site_ids:
            states = repository.item_states_for_site(conn, site_id)
            repository.update_site_rollup(
                conn,
                site_id=site_id,
                rolled_up_status=domain.rollup_site_status(states),
            )

        rows: list[OutboxRow] = []
        if project_created:
            rows.append(
                events.write_project_create_event(
                    conn, row=project, base_path=BASE_PATH, order_id=order_id
                )
            )

        # Derive the milestone (D7): due_date = the order's requested
        # completion date. An order without one derives no milestone (the
        # contract's Milestone.dueDate is required — nothing is invented).
        if requested_completion is not None:
            milestone, milestone_created = repository.find_or_create_milestone(
                conn,
                project_id=project_id,
                order_project_id=order_row_id,
                name=_MILESTONE_NAME,
                due_date=requested_completion,
            )
            if milestone_created:
                rows.append(
                    events.write_milestone_state_change_event(
                        conn, row=milestone, order_id=order_id
                    )
                )
            elif _norm_dt(milestone["due_date"]) != _norm_dt(requested_completion):
                # A revision moved the order's requested completion date: sync
                # the milestone and audit **one update entry per site the
                # milestone's order is delivered to** (join milestone →
                # project_order → project_order_site → site; a single-site
                # order → exactly one entry). The D7 entity enum stays
                # unchanged — the entry rides the ``projectSite`` entity with
                # the milestone order refs in ``context`` (m-1555 item 4).
                old_due = milestone["due_date"]
                repository.update_milestone_due_date(
                    conn,
                    milestone_id=str(milestone["id"]),
                    due_date=requested_completion,
                )
                for site_id in repository.site_ids_for_order(conn, order_row_id):
                    audit.write(
                        conn,
                        entity_type="projectSite",
                        entity_id=site_id,
                        action="update",
                        actor=actor,
                        correlation_id=correlation_id,
                        old_values={"dueDate": _audit_iso(old_due)},
                        new_values={"dueDate": _audit_iso(requested_completion)},
                        context={
                            "milestoneId": str(milestone["id"]),
                            "orderId": order_id,
                            "field": "dueDate",
                            "oldValue": _audit_iso(old_due),
                            "newValue": _audit_iso(requested_completion),
                        },
                    )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    # add-pm-assignment-and-checklists (task 8.1, D3): AFTER the creation
    # transaction commits, the fail-safe rule evaluation runs — any failure
    # leaves the project unassigned (the queue is the recovery path) and never
    # blocks or rolls back creation. Gated on this call having created the
    # project (a redelivered event that observed the committed state does not
    # re-evaluate).
    if created:
        assignment_domain.apply_assignment_rules(
            deps.get_provider(),
            project_id=created["project_id"],
            customer_external_id=customer_external_id,
            order_id=order_id,
        )
    return rows


# --------------------------------------------------------------------------
# The site-writer seam (design › Workflows 7 — add-entity-audit-trail 5.2)
# --------------------------------------------------------------------------


def write_site(
    conn: Executor,
    *,
    site_id: str,
    changes: dict[str, Any],
    actor: tuple[str, ActorType],
    correlation_id: str,
    order_id: str | None = None,
) -> None:
    """The site-writer seam: apply site attribute/state changes and audit them
    in the caller's transaction.

    Change #9's enrichment write will call this seam with the submitting
    system's **verified** principal; until then the readiness scenario is
    staged through any system-actor call (design › Workflows 7 — the scenario
    pins the audit behavior: a ``stateChange`` entry, the system actor and the
    old/new readiness states — not the #9 mechanism).

    ``changes`` keys are ``project_site`` columns (``site_name``,
    ``place_ref``, ``rolled_up_status``). A ``rolled_up_status`` change is a
    **state** transition (``stateChange``); any other attribute change is an
    ``update``. The write and the entry commit atomically (T-3).
    """
    old = repository.get_site_by_id(conn, site_id)
    if old is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"site '{site_id}' does not exist"
        )
    repository.update_site_fields(conn, site_id=site_id, **changes)
    new = repository.get_site_by_id(conn, site_id)
    if new is None:  # pragma: no cover — the row was just read
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message=f"site '{site_id}' vanished")
    if old["rolled_up_status"] != new["rolled_up_status"]:
        audit.write(
            conn,
            entity_type="projectSite",
            entity_id=site_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values={"rolledUpStatus": old["rolled_up_status"]},
            new_values={"rolledUpStatus": new["rolled_up_status"]},
        )
        return
    old_map: dict[str, Any] = {}
    new_map: dict[str, Any] = {}
    for column, field in _SITE_AUDIT_FIELDS.items():
        if column in changes:
            old_map[field] = _audit_iso(old.get(column))
            new_map[field] = _audit_iso(new.get(column))
    if old_map:
        audit.write(
            conn,
            entity_type="projectSite",
            entity_id=site_id,
            action="update",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values=old_map,
            new_values=new_map,
        )


# --------------------------------------------------------------------------
# Flow 2 — refresh_rollup (the per-site and milestone roll-up)
# --------------------------------------------------------------------------


def refresh_rollup(order_id: str) -> list[OutboxRow]:
    """The roll-up refresh (design §3 Flow 2). Returns the outbox rows
    written by the transaction (empty when nothing changed)."""
    # Read the CURRENT order state over M2M (the event is a trigger — T5).
    order_resource = deps.get_order_client().get_order(order_id)
    order_state = _order_state(order_resource)
    requested_completion = _parse_datetime(
        order_resource.get("requestedCompletionDate")
    )

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            # The order was never linked to a project (an event arrived
            # before its create trigger) — nothing to roll up.
            return []
        order_row_id = str(order["id"])

        # Update the order state + its item rows (D4 — same transaction).
        repository.update_order_state(
            conn,
            order_project_id=order_row_id,
            order_state=order_state,
            requested_completion_date=requested_completion,
        )
        repository.update_order_item_states(
            conn, order_project_id=order_row_id, state=order_state
        )

        # Recompute each affected site's roll-up (cancelled items excluded).
        for site_id in repository.site_ids_for_order(conn, order_row_id):
            states = repository.item_states_for_site(conn, site_id)
            repository.update_site_rollup(
                conn,
                site_id=site_id,
                rolled_up_status=domain.rollup_site_status(states),
            )

        # Re-evaluate the milestone: achieved when all its order's items are
        # in a final successful state (D7). Achievement is one-way (an
        # achieved milestone is never un-achieved).
        rows: list[OutboxRow] = []
        milestone = repository.get_milestone_by_order(conn, order_row_id)
        if milestone is not None and milestone["state"] != "achieved":
            item_states = repository.item_states_for_order(conn, order_row_id)
            if domain.milestone_achievable(item_states):
                repository.update_milestone_achieved(
                    conn,
                    milestone_id=str(milestone["id"]),
                    achieved_at=datetime.now(UTC),
                )
                updated = repository.get_milestone_by_id(conn, str(milestone["id"]))
                if updated is not None:
                    rows.append(
                        events.write_milestone_state_change_event(
                            conn,
                            row=updated,
                            order_id=repository.get_order_id_by_row(conn, order_row_id),
                        )
                    )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows


# --------------------------------------------------------------------------
# Flow 3 — apply_jeopardy (the forward seam, D5/T6)
# --------------------------------------------------------------------------


def apply_jeopardy(signal: domain.JeopardySignal) -> list[OutboxRow]:
    """Apply one validated jeopardy signal (design §3 Flow 3). Returns the
    outbox rows written by the transaction (empty when nothing changed).

    The payload shape is validated by the caller **before** this runs (T6 —
    malformed → permanent ack, no partial write); the milestone's jeopardy is
    **recomputed from the projection rows**, never taken from the raw signal.
    """

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, signal.order_id)
        if order is None:
            # The order is not linked to any project **yet** — an
            # out-of-order signal (its create event has not been processed)
            # is transient (RC-3): redelivery re-checks once the order is
            # linked; a genuinely dead order exhausts the redeliveries into
            # the DLQ (the designed operator-redrive path). "Not yet linked"
            # must not be conflated with "never linked" (permanent).
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="OrderNotLinkedYet",
                message=f"product order '{signal.order_id}' is not linked to a project",
            )
        order_row_id = str(order["id"])

        updated = repository.set_order_item_jeopardy(
            conn,
            order_project_id=order_row_id,
            order_item_id=signal.order_item_id,
            jeopardy=signal.jeopardy,
            reason=signal.reason,
        )
        if not updated:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"order item '{signal.order_item_id}' is not projected",
            )

        # Recompute the milestone's jeopardy from the projection rows (T6).
        rows: list[OutboxRow] = []
        milestone = repository.get_milestone_by_order(conn, order_row_id)
        if milestone is not None:
            items = repository.get_order_items(conn, order_row_id)
            jeopardy, reason = domain.milestone_jeopardy(items)
            if (
                milestone["jeopardy"] != jeopardy
                or milestone["jeopardy_reason"] != reason
            ):
                repository.update_milestone_jeopardy(
                    conn,
                    milestone_id=str(milestone["id"]),
                    jeopardy=jeopardy,
                    reason=reason,
                )
                updated_milestone = repository.get_milestone_by_id(
                    conn, str(milestone["id"])
                )
                if updated_milestone is not None:
                    rows.append(
                        events.write_milestone_state_change_event(
                            conn,
                            row=updated_milestone,
                            order_id=repository.get_order_id_by_row(conn, order_row_id),
                        )
                    )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows
