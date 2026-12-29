"""The inbound appointment-notification ingress (add-appointment-flowback;
ADR-0030; design › LLD Entry 1).

``POST /notifications/{systemId}`` — the hub's first inbound event surface and
its first event production (D3). Ordered steps (each inside the single route
handler, design › LLD Entry 1):

1. **Correlation id** — the delivered ``tmf_handler`` correlation step;
2. **System lookup** — point-read ``hub_system`` by id (``deleted_at IS
   NULL``, no cache — a registry edit takes effect on the next delivery);
   unknown/deleted **or no ``inbound.notification`` declaration** → ``404``
   (logged with the correlation id, nothing else runs);
3. **Authentication** — the shared :func:`integration_hub.receiver.verify_inbound`
   (per-entry HMAC or OAuth bearer — one implementation, two routes); failure
   → ``401``, nothing mapped, nothing published;
4. **Size bound** — raw body over 256 KB (the publish boundary's rule-0 bound)
   → ``400 PayloadTooLarge``, checked **before** any evaluation;
5. **Mapping** — resolve the declared mapping's **active** version (no cache —
   a newly activated version governs the very next delivery) and evaluate it
   against the raw body (the delivered compile-validated, data-only,
   time-limited JSONata path);
6. **Closed-model validation** — the mapped output is validated against the
   closed :class:`NotificationMapped` model **before** the outbox row and
   before any publish;
7. **Accept transaction** — one OCC-retried DSQL transaction: the
   ``hub_outbox`` row (via the delivered :class:`OutboxWriter` —
   ``assert_no_secrets`` over the full envelope; the raw vendor body never
   enters it) **plus** the ``hub_notification`` accepted row (``event_id`` =
   the outbox row id == envelope ``eventId``). A unique violation on the
   dedupe triple rolls back and takes the **dedupe-hit branch**;
8. **Post-commit publish** — the envelope (``source =
   urn:galaxy:integration-hub``, extensions ``systemid``/``externalid``/
   ``correlationid``, **no ``orderid``**) through the hub publisher, then the
   conditional ``published_at`` mark. Publish failure → ``503`` (retryable;
   converges on the dedupe branch; the sweeper republishes regardless).

**Notification-id derivation contract (mapping authors).** A vendor that sends
no explicit notification id must have its mapping *derive* a deterministic one
— the recommended derivation is a digest of the notification's identifying
fields (``externalRef|eventKind|state|validForStart|validForEnd``). The
platform requires only that the id is a non-empty string **stable across
re-deliveries of the same notification**: an unstable id defeats hub-side
dedupe but never double-creates on the PM side (the
``(source_system_id, source_external_ref)`` match is the backstop, D6).

**Retry policy:** the route performs no internal retries beyond the OCC
transaction retry — every failure answer is final for that delivery (4xx =
the external system must not retry unchanged; 503 = may retry, converges on
the dedupe branch).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Literal

from galaxy_common import TmfApiError, TmfErrorKind, db
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from integration_hub import deps, mappings, receiver, repository

__all__ = [
    "MAX_BODY_BYTES",
    "NotificationMapped",
    "NotificationResult",
    "receive_notification",
]

_logger = logging.getLogger(__name__)

#: The route's raw-body bound (the publish boundary's rule-0 bound; design ›
#: LLD Entry 1 step 4) — checked before any evaluation.
MAX_BODY_BYTES = 256 * 1024

#: The hub's publishing component (envelope ``source`` = ``urn:galaxy:<component>``
#: — the boundary-enforced form, D3).
COMPONENT = "integration-hub"

#: The two hub-sourced event types (contracts/asyncapi/integration-hub.yaml).
APPOINTMENT_CREATE = "AppointmentCreateEvent"
APPOINTMENT_STATE_CHANGE = "AppointmentStateChangeEvent"

#: The TMF646 lifecycle statuses (the ``state`` enum — contract ›
#: HubAppointmentNotificationBody.appointment.status).
AppointmentStatus = Literal[
    "initialized", "confirmed", "cancelled", "completed", "failed"
]

#: The writer for the component's outbox table (validated table name; the
#: event-hub sweeper covers it via ``GALAXY_OUTBOX_TABLES`` — config only).
_writer = OutboxWriter("hub_outbox")


class Participant(BaseModel):
    """A participant (the PM consumer's closed ``_Participant`` shape, RC-1):
    ``id`` and ``role`` are required non-empty strings, ``name`` is optional;
    unknown keys are rejected. Enforcing the same closed shape at ingress
    prevents a hub-accepted notification from being rejected downstream as
    ``payload-invalid``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    name: str | None = None


class Place(BaseModel):
    """An appointment place (the PM consumer's closed ``_Place`` shape, RC-1):
    ``id`` and ``name`` are optional strings; unknown keys are rejected."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str | None = None
    name: str | None = None


class NotificationMapped(BaseModel):
    """The closed model the mapped output is validated against (design › LLD
    Entry 1 step 6; threat-model T-5) — **before** the outbox row and before
    any publish.

    Per-event-kind rules (the asyncapi contract expresses them as channel
    documentation; this model is the enforcement):

    - ``create``: a valid time window is required
      (``validForStart < validForEnd``);
    - ``update``: at least one of ``state`` / window / ``relatedPlace`` /
      ``relatedParty`` (the reschedule fields) must be present;
    - ``state`` (when present) is in the TMF646 enum.

    ``relatedParty``/``relatedPlace`` are the participants/place of the design
    text's "state/window/place/participants" — the same names the appointment
    resource and the asyncapi body use (one shape end to end, no drift), in
    the same closed shape the PM consumer enforces (:class:`Participant` /
    :class:`Place`, RC-1)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    eventKind: Literal["create", "update"]
    externalRef: str = Field(min_length=1)
    notificationId: str = Field(min_length=1)
    projectRef: str = Field(min_length=1)
    siteRef: str | None = None
    category: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    validForStart: datetime | None = None
    validForEnd: datetime | None = None
    state: AppointmentStatus | None = None
    relatedParty: list[Participant] | None = None
    relatedPlace: Place | None = None

    @model_validator(mode="after")
    def _check_kind_rules(self) -> NotificationMapped:
        if self.eventKind == "create":
            if self.validForStart is None or self.validForEnd is None:
                raise ValueError(
                    "a create notification requires the time window "
                    "(validForStart/validForEnd)"
                )
            if self.validForStart >= self.validForEnd:
                raise ValueError("validForStart must be before validForEnd")
        else:
            has_window = self.validForStart is not None and self.validForEnd is not None
            if not (
                self.state is not None
                or has_window
                or self.relatedPlace is not None
                or self.relatedParty
            ):
                raise ValueError(
                    "an update notification requires at least one of state, "
                    "the time window, place or participants"
                )
        return self


class NotificationResult(BaseModel):
    """The route's outcome (contract › NotificationResponse)."""

    model_config = ConfigDict(populate_by_name=True)

    status: int
    result: str


def _correlation_id() -> str:
    """The active request's correlation id (the delivered correlation step
    always populates it on the route path)."""
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _payload_hash(raw_body: str) -> str:
    """SHA-256 hex of the raw body — the audit proves *which* payload was
    accepted/rejected without storing customer data (the delivered hub
    logging pattern; never the body)."""
    return hashlib.sha256(raw_body.encode("utf-8")).hexdigest()


def _invalid_notification_payload(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidNotificationPayload",
        message=message,
    )


def _audit_rejection(
    *,
    system_id: str,
    raw_body: str,
    correlation_id: str,
) -> None:
    """The ``outcome=rejected_mapping`` audit row (design › LLD Entry 1 step
    5). ``external_ref`` / ``notification_id`` are **always NULL** on a
    rejected row: the unique dedupe key treats NULL-bearing rows as distinct
    (Postgres/DSQL semantics), so **every** rejected delivery appends its own
    audit row — re-delivery of a mapping-failed payload stays visible, which
    is the audit-correct behavior (design › Data model › 1, migration 0018).
    ``payload_hash`` identifies the delivery; the correlation id ties it to
    the logs."""

    def work(conn: Any) -> None:
        repository.insert_notification(
            conn,
            system_id=system_id,
            external_ref=None,
            notification_id=None,
            outcome="rejected_mapping",
            event_type=None,
            event_id=None,
            payload_hash=_payload_hash(raw_body),
            correlation_id=correlation_id,
        )

    try:
        db.transaction(work, provider=deps.get_provider())
    except Exception as exc:  # noqa: BLE001 — the audit write must never mask
        # the 400 (the delivery is rejected either way; the audit gap is a
        # logged operational concern, the delivered hub pattern).
        _logger.warning(
            "rejected-notification audit write failed",
            extra={"system_id": system_id, "error_type": type(exc).__name__},
        )


def _mapped_to_event(mapped: NotificationMapped) -> dict[str, Any]:
    """The ``data.event`` body (contract › HubAppointmentNotificationBody):
    required ``appointment`` (with ``externalRef``), ``projectRef``,
    ``notificationId``; optional ``siteRef``. The appointment carries the
    mapped TMF646 shape — the raw vendor payload never rides it."""
    appointment: dict[str, Any] = {"externalRef": mapped.externalRef}
    if mapped.category is not None:
        appointment["category"] = mapped.category
    if mapped.description is not None:
        appointment["description"] = mapped.description
    if mapped.validForStart is not None and mapped.validForEnd is not None:
        appointment["validFor"] = {
            "start": mapped.validForStart.isoformat(),
            "end": mapped.validForEnd.isoformat(),
        }
    if mapped.state is not None:
        appointment["status"] = mapped.state
    if mapped.relatedParty:
        appointment["relatedParty"] = [
            participant.model_dump(exclude_none=True)
            for participant in mapped.relatedParty
        ]
    if mapped.relatedPlace is not None:
        appointment["relatedPlace"] = mapped.relatedPlace.model_dump(exclude_none=True)
    body: dict[str, Any] = {
        "appointment": appointment,
        "projectRef": mapped.projectRef,
        "notificationId": mapped.notificationId,
    }
    if mapped.siteRef is not None:
        body["siteRef"] = mapped.siteRef
    return body


def _event_spec(mapped: NotificationMapped) -> EventSpec:
    """The event spec (D3): ``type = galaxy.integration-hub.Appointment{Create,
    StateChange}Event``, ``subject`` = the external reference (the only stable
    id at publish time), **no ``orderid``** (the event names contain no
    ``Order`` — the delivered deterministic rule)."""
    event_type = (
        APPOINTMENT_CREATE if mapped.eventKind == "create" else APPOINTMENT_STATE_CHANGE
    )
    return EventSpec(
        component=COMPONENT,
        event_type=event_type,
        subject=mapped.externalRef,
        event=_mapped_to_event(mapped),
        order_id=None,
    )


def _is_unique_violation(exc: BaseException) -> bool:
    """True for a duplicate-key violation (SQLSTATE 23505) — the real psycopg
    error **and** the test fake's equivalent (the registry's detection)."""
    return getattr(exc, "sqlstate", None) == "23505"


def _ingest(
    *,
    system_id: str,
    mapped: NotificationMapped,
    raw_body: str,
    correlation_id: str,
) -> tuple[str, OutboxRow | None]:
    """The accept transaction (design › LLD Entry 1 step 7; task 4.3): one
    OCC-retried DSQL transaction inserting the ``hub_outbox`` row (the
    delivered writer — ``assert_no_secrets`` over the full envelope before the
    row) **plus** the ``hub_notification`` accepted row (``event_id`` = the
    outbox row id == envelope ``eventId``). On the unique violation of the
    dedupe triple the transaction rolls back and the dedupe-hit branch runs.

    Returns ``("accepted", row)`` or ``("duplicate", None)``."""
    spec = _event_spec(mapped)
    payload_hash = _payload_hash(raw_body)

    def work(conn: Any) -> OutboxRow:
        # The outbox row first: its id IS the envelope eventId the audit row
        # carries (one source of truth — the delivered writer). The hub's
        # ``systemid`` / ``externalid`` extensions ride the envelope (D3;
        # merged under the platform-controlled keys by build_envelope).
        outbox_row = _writer.write(
            conn,
            spec,
            correlation_id=correlation_id,
            extensions={
                "systemid": system_id,
                "externalid": mapped.externalRef,
            },
        )
        repository.insert_notification(
            conn,
            system_id=system_id,
            external_ref=mapped.externalRef,
            notification_id=mapped.notificationId,
            outcome="accepted",
            event_type=spec.event_type,
            event_id=outbox_row.id,
            payload_hash=payload_hash,
            correlation_id=correlation_id,
        )
        return outbox_row

    try:
        outbox_row = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:
        if not _is_unique_violation(exc):
            raise
        # The dedupe-hit branch (D4 convergence pin): the notification is
        # durably accepted (the winning transaction committed) — respond 200
        # unconditionally; a 5xx here would push the external system into a
        # retry loop against a committed fact.
        _dedupe_hit(
            system_id=system_id,
            mapped=mapped,
            correlation_id=correlation_id,
        )
        return "duplicate", None
    return "accepted", outbox_row


def _dedupe_hit(
    *,
    system_id: str,
    mapped: NotificationMapped,
    correlation_id: str,
) -> None:
    """The dedupe-hit branch (design › LLD Entry 1 step 7): point-read the
    winning row's ``event_id`` → ``hub_outbox`` row; if ``published_at IS
    NULL``, attempt **one** immediate republish through the same post-commit
    publish path (the sweeper's conditional mark and the publisher's own
    conditional mark make a double-publish effect-free — consumer ``eventId``
    dedupe is the final layer). Best-effort: every failure is absorbed (the
    sweeper republishes within ~60–120 s regardless)."""

    def work(conn: Any) -> dict[str, Any] | None:
        winner = repository.load_notification_by_triple(
            conn,
            system_id=system_id,
            external_ref=mapped.externalRef,
            notification_id=mapped.notificationId,
        )
        if winner is None or winner["event_id"] is None:
            return None
        return repository.load_outbox_row(conn, winner["event_id"])

    try:
        outbox_row = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:  # noqa: BLE001 — best-effort branch
        _logger.warning(
            "dedupe-hit lookup failed; the sweeper will republish",
            extra={"system_id": system_id, "error_type": type(exc).__name__},
        )
        return
    if outbox_row is None or outbox_row["published_at"] is not None:
        return
    envelope = outbox_row["payload"]
    if not isinstance(envelope, dict) or not envelope:
        return
    try:
        deps.get_publisher().publish(envelope)
    except Exception as exc:  # noqa: BLE001 — best-effort republish
        _logger.warning(
            "dedupe-hit republish failed; the sweeper will recover the row",
            extra={
                "system_id": system_id,
                "eventId": outbox_row["id"],
                "error_type": type(exc).__name__,
            },
        )
        return

    def mark(conn: Any) -> None:
        from galaxy_common.outbox import mark_outbox_published

        mark_outbox_published(conn, outbox_row["id"], "hub_outbox")

    try:
        db.transaction(mark, provider=deps.get_provider())
    except Exception as exc:  # noqa: BLE001 — marking is best-effort
        _logger.warning(
            "dedupe-hit republish marking failed; the sweeper will republish",
            extra={"system_id": system_id, "error_type": type(exc).__name__},
        )


def _publish_accepted(outbox_row: OutboxRow, *, system_id: str) -> None:
    """The post-commit publish (design › LLD Entry 1 step 8): publish the
    committed envelope, then the conditional ``published_at`` mark. A publish
    failure raises ``503 ServiceUnavailable`` (retryable — the rows are
    committed, acceptance stands, the retry converges on the dedupe branch
    and the sweeper republishes the unpublished row regardless)."""
    try:
        deps.get_publisher().publish(outbox_row.envelope)
    except HubPublishError as exc:
        _logger.warning(
            "hub publish failed; the outbox sweeper will recover the row",
            extra={
                "system_id": system_id,
                "eventId": outbox_row.id,
                "status": exc.status,
            },
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="the notification was accepted but the event publish failed; "
            "retry is safe (the delivery converges on the dedupe branch)",
        ) from exc
    except Exception as exc:
        _logger.warning(
            "hub publish errored; the outbox sweeper will recover the row",
            extra={
                "system_id": system_id,
                "eventId": outbox_row.id,
                "error_type": type(exc).__name__,
            },
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="the notification was accepted but the event publish failed; "
            "retry is safe (the delivery converges on the dedupe branch)",
        ) from exc

    def mark(conn: Any) -> None:
        from galaxy_common.outbox import mark_outbox_published

        mark_outbox_published(conn, outbox_row.id, "hub_outbox")

    try:
        db.transaction(mark, provider=deps.get_provider())
    except Exception as exc:  # noqa: BLE001 — marking is best-effort; the
        # sweeper republishes and consumers dedupe on eventId.
        _logger.warning(
            "outbox publish marking failed; the sweeper will republish "
            "(consumers dedupe on eventId)",
            extra={"system_id": system_id, "error_type": type(exc).__name__},
        )


def receive_notification(
    *,
    system_id: str,
    headers: dict[str, str],
    raw_body: str,
) -> NotificationResult:
    """The notifications ingress pipeline (design › LLD Entry 1). Raises the
    TMF errors above; returns the ``200`` outcome."""
    correlation_id = _correlation_id()

    # -- Step 2: system lookup (no cache — a registry edit takes effect on
    # the next delivery; unknown/deleted or no declaration → 404). --------
    def load(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, system_id)

    entry = db.transaction(load, provider=deps.get_provider())
    if entry is None:
        _logger.warning(
            "notification for an unregistered system rejected",
            extra={"system_id": system_id, "correlation_id": correlation_id},
        )
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no live registry entry '{system_id}'",
        )
    inbound = entry.get("inbound")
    mapping_ref = (
        (inbound or {}).get("notification", {}).get("mapping")
        if isinstance(inbound, dict)
        else None
    )
    if not mapping_ref:
        _logger.warning(
            "notification for a system without an inbound declaration rejected",
            extra={"system_id": system_id, "correlation_id": correlation_id},
        )
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"registry entry '{system_id}' has no inbound notification declaration",
        )

    # -- Step 3: authentication (the shared per-entry helper — one
    # implementation, two routes; never user tokens, TM-IH-03). ------------
    receiver.verify_inbound(entry=entry, headers=headers, raw_body=raw_body)

    # -- Step 4: the size bound, before any evaluation. --------------------
    if len(raw_body.encode("utf-8")) > MAX_BODY_BYTES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="PayloadTooLarge",
            message=f"notification body exceeds the {MAX_BODY_BYTES} byte bound",
        )

    # -- Step 5: the active mapping (no cache — a newly activated version
    # governs the very next delivery). ------------------------------------
    try:
        payload: Any = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        _audit_rejection(
            system_id=system_id,
            raw_body=raw_body,
            correlation_id=correlation_id,
        )
        raise _invalid_notification_payload(
            "notification body is not valid JSON"
        ) from None
    if not isinstance(payload, dict):
        payload = {}
    try:
        mapping = mappings.resolve_active_mapping(str(mapping_ref))
    except mappings.MappingNotActiveError:
        _audit_rejection(
            system_id=system_id,
            raw_body=raw_body,
            correlation_id=correlation_id,
        )
        raise _invalid_notification_payload(
            f"notification mapping '{mapping_ref}' has no active version"
        ) from None
    timeout_ms = deps.get_config().mapping_timeout_ms
    try:
        mapped_raw = mappings.evaluate_expression(
            str(mapping["expression"]), payload, timeout_ms=timeout_ms
        )
    except (
        mappings.MappingTimeoutError,
        mappings.MappingEvaluationError,
        mappings.InvalidMappingExpressionError,
    ):
        _audit_rejection(
            system_id=system_id,
            raw_body=raw_body,
            correlation_id=correlation_id,
        )
        raise _invalid_notification_payload(
            f"notification payload does not satisfy the mapping '{mapping_ref}'"
        ) from None

    # -- Step 6: the closed-model validation (before the outbox row and any
    # publish). -----------------------------------------------------------
    if not isinstance(mapped_raw, dict):
        _audit_rejection(
            system_id=system_id,
            raw_body=raw_body,
            correlation_id=correlation_id,
        )
        raise _invalid_notification_payload(
            f"the mapping '{mapping_ref}' did not yield an object"
        )
    try:
        mapped = NotificationMapped.model_validate(mapped_raw)
    except ValidationError as exc:
        _audit_rejection(
            system_id=system_id,
            raw_body=raw_body,
            correlation_id=correlation_id,
        )
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _invalid_notification_payload(
            f"{field}: {first.get('msg', 'invalid notification')}"
        ) from exc

    # -- Step 7: the accept transaction (audit + dedupe + outbox). --------
    result, outbox_row = _ingest(
        system_id=system_id,
        mapped=mapped,
        raw_body=raw_body,
        correlation_id=correlation_id,
    )
    if result == "duplicate":
        return NotificationResult(status=200, result="duplicate")

    # -- Step 8: the post-commit publish. ---------------------------------
    assert outbox_row is not None  # the accepted branch always carries it
    _publish_accepted(outbox_row, system_id=system_id)
    return NotificationResult(status=200, result="accepted")
