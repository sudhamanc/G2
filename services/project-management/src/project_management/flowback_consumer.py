"""The PM flowback consumer (add-appointment-flowback, design › LLD Entry 2;
tasks 7.1/7.2).

``project_management.flowback_consumer.handler`` — the SQS event-source entry
on the pre-provisioned ``galaxy-eventhub-project-management-flowback`` queue +
DLQ (``maxReceiveCount`` 5), mirroring the delivered ``consumer.py`` pattern
(``ReportBatchItemFailures``, batch size 10, structured outcome log +
``FlowbackOutcomes`` metric per message).

**Message contract:** ``MessageBody`` = the EventBridge event JSON whose
``detail`` is the CloudEvents envelope (delivered unchanged by the hub). The
consumer takes ``detail.type``, ``detail.data.eventId``,
``detail.correlationid`` and the hub extensions ``systemid`` / ``externalid``.

Ordered steps (design › LLD Entry 2):

1. **Envelope parse** — malformed → permanent ack (logged);
2. **Dedupe claim** — conditional ``PutItem`` on the platform dedupe table
   (``galaxy-event-dedupe``, env ``EVENT_DEDUPE_TABLE_NAME`` — fail fast at
   module load), claim key ``project-management-flowback#<eventId>``, TTL 7
   days. Claim exists → ``ack (outcome=duplicate)``. Claim **released** on a
   transient failure before raising (a post-fix redrive reprocesses);
3. **Branch on ``detail.type``** — the two hub event types drive ingestion;
   any other ``galaxy.integration-hub.*`` type → dedupe + log, no behavior
   (the ``component=integration-hub`` listener query future-proofs the
   channel);
4. **Ingestion transaction** (one DSQL transaction, OCC-retried): resolve
   ``projectRef`` → ``project_customer_project`` (parameterized; the ref is
   the project's id — a non-uuid or unknown ref is unresolvable) and
   ``siteRef`` **verified to belong to the project** (the delivered
   ``validate_site_for_project`` rule); unresolvable →
   ``project_flowback_rejection`` row (closed reason code + correlation id)
   and ack (permanent — never retried into a double effect). Resolvable →
   match ``project_appointment`` by ``(source_system_id, source_external_ref)``
   → create / state-change / reschedule / no-op / reject per the pure
   :mod:`project_management.flowback` policy, with
   ``created_by = 'system:' || source_system_id`` and the delivered timestamp
   columns;
5. **Post-commit publish** — the delivered ``events.publish_rows`` path
   (``HubPublishError`` → log + move on; the sweeper republishes —
   at-least-once, consumer dedupe on the far side). **Announcements (7.2):**
   the delivered ``write_appointment_create_event`` /
   ``write_appointment_state_change_event`` writers (the **same** spec
   builders the native path uses — one envelope definition, no drift) write
   into ``project_outbox`` **inside the same transaction**; the inbound
   event's ``correlationid`` is carried into the announcement (D9 — the
   processing runs under ``use_correlation(inbound)``). Applied reschedules
   and rejected flowbacks publish nothing;
6. **Ack** — permanent outcomes (rejections, duplicates, malformed) ack;
   transient outcomes (DSQL/OCC exhaustion, publish-secret unavailability)
   release the claim + report the batch-item failure → SQS redelivery → DLQ
   after 5 attempts. A stale notification's rejection is permanent (the
   policy re-validates against the committed state inside the transaction).

**Auth:** the queue is the authorization boundary — IAM-only delivery from
the hub's bus rule; the consumer runs **no JWT/Cedar step** (the ingestion
path makes no user-level decision, D11).
"""

from __future__ import annotations

import json
import os
import time
import uuid as uuid_module
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common import db
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from project_management import (
    appointments,
    deps,
    domain,
    events,
    flowback,
    repository,
)
from project_management.config import BASE_PATH

__all__ = ["CONSUMER_ID", "DEDUPE_TTL_S", "handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The consumer's identity (the dedupe key prefix).
CONSUMER_ID = "project-management-flowback"

#: Dedupe claim TTL: 7 days (the delivered event-hub D5 pattern).
DEDUPE_TTL_S = 7 * 24 * 3600

#: The consumed hub event types (the hub registration query
#: ``component=integration-hub`` delivers them all; the consumer branches).
_HUB_CREATE = "galaxy.integration-hub.AppointmentCreateEvent"
_HUB_STATE_CHANGE = "galaxy.integration-hub.AppointmentStateChangeEvent"
_HUB_PREFIX = "galaxy.integration-hub."

#: The dedupe table name — resolved at module load and **fail fast** (S-3):
#: the stack always sets it; a missing env is a deployment defect that must
#: surface at cold start, never target a guessed table at runtime.
_DEDUPE_TABLE = (
    os.environ.get("EVENT_DEDUPE_TABLE_NAME")
    or os.environ.get("GALAXY_DEDUPE_TABLE")
    or ""
)
if not _DEDUPE_TABLE:
    raise RuntimeError("EVENT_DEDUPE_TABLE_NAME (or GALAXY_DEDUPE_TABLE) must be set")


# --------------------------------------------------------------------------
# The PM-side closed model (defense in depth — the hub's closed model already
# validated; a hub-published event that still fails here is the
# ``payload-invalid`` rejection, design › Handlers › 3)
# --------------------------------------------------------------------------


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class _Window(_ClosedModel):
    start: datetime
    end: datetime


class _Participant(_ClosedModel):
    id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    name: str | None = None


class _Place(_ClosedModel):
    id: str | None = None
    name: str | None = None


class _AppointmentBody(_ClosedModel):
    externalRef: str = Field(min_length=1)
    category: str | None = None
    description: str | None = None
    validFor: _Window | None = None
    relatedParty: list[_Participant] = Field(default_factory=list)
    relatedPlace: _Place | None = None
    status: str | None = None


class FlowbackEventBody(_ClosedModel):
    """The hub event's ``data.event`` body (contract ›
    HubAppointmentNotificationBody)."""

    appointment: _AppointmentBody
    projectRef: str = Field(min_length=1)
    siteRef: str | None = None
    notificationId: str = Field(min_length=1)


# --------------------------------------------------------------------------
# Dedupe claim (the delivered claim mechanics — the service-ordering pattern)
# --------------------------------------------------------------------------


def _claim_or_skip(event_id: str) -> bool:
    """Conditional PutItem claim; returns False when the event is a duplicate
    (the design › LLD Entry 2 step 2 dedupe-claim mechanics)."""
    claim_key = f"{CONSUMER_ID}#{event_id}"
    try:
        deps.get_dedupe_client().Table(_DEDUPE_TABLE).put_item(
            Item={
                "consumer_event_id": claim_key,
                "expires_at": int(time.time()) + DEDUPE_TTL_S,
            },
            ConditionExpression="attribute_not_exists(consumer_event_id)",
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _release_claim(event_id: str) -> None:
    """Release the claim on a transient failure (the delivered pattern — a
    post-fix redrive reprocesses). Best-effort."""
    try:
        deps.get_dedupe_client().Table(_DEDUPE_TABLE).delete_item(
            Key={"consumer_event_id": f"{CONSUMER_ID}#{event_id}"}
        )
    except Exception as exc:  # noqa: BLE001 — the release is best-effort
        _logger.warning(
            "dedupe claim release failed",
            extra={"event_id": event_id, "error_type": type(exc).__name__},
        )


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


# --------------------------------------------------------------------------
# The ingestion transaction (design › LLD Entry 2 step 4; Handlers › 3)
# --------------------------------------------------------------------------


def _resolve_project(conn: Any, project_ref: str) -> dict[str, Any] | None:
    """``projectRef`` → ``project_customer_project`` (parameterized). The ref
    is the project's id; a non-uuid or unknown ref is unresolvable (the
    rejection path)."""
    try:
        uuid_module.UUID(project_ref)
    except (ValueError, AttributeError, TypeError):
        return None
    return repository.get_project_by_id(conn, project_ref)


def _to_notification(
    body: FlowbackEventBody,
    *,
    system_id: str,
    external_ref: str,
    event_kind: str,
) -> flowback.FlowbackNotification:
    appointment = body.appointment
    return flowback.FlowbackNotification(
        event_kind=event_kind,
        external_ref=external_ref,
        notification_id=body.notificationId,
        project_ref=body.projectRef,
        site_ref=body.siteRef,
        category=appointment.category,
        description=appointment.description,
        valid_for_start=appointment.validFor.start if appointment.validFor else None,
        valid_for_end=appointment.validFor.end if appointment.validFor else None,
        state=appointment.status,
        related_party=[
            p.model_dump(exclude_none=True) for p in appointment.relatedParty
        ],
        related_place=(
            appointment.relatedPlace.model_dump(exclude_none=True)
            if appointment.relatedPlace is not None
            else None
        ),
    )


def _to_record_state(row: dict[str, Any]) -> flowback.RecordState:
    return flowback.RecordState(
        status=str(row["status"]),
        valid_for_start=row["valid_for_start"],
        valid_for_end=row["valid_for_end"],
        related_party=list(row.get("related_party") or []),
        related_place=dict(row.get("related_place") or {}),
    )


def _ingest(
    conn: Any,
    *,
    system_id: str,
    external_ref: str,
    event_id: str,
    body: FlowbackEventBody,
    correlation_id: str,
    event_kind: str,
) -> tuple[str, list[Any]]:
    """One ingestion transaction's work function. Returns
    ``(outcome, outbox_rows)`` — the outcome is the structured-log value
    (``created`` / ``state-changed`` / ``rescheduled`` / ``no-op`` /
    ``rejected``); the outbox rows publish only for ``created`` /
    ``state-changed`` (D9 — applied reschedules and rejected flowbacks
    publish nothing)."""
    # -- Resolution: projectRef → project; siteRef verified to belong. -----
    project = _resolve_project(conn, body.projectRef)
    if project is None:
        _record_rejection(
            conn,
            system_id=system_id,
            external_ref=external_ref,
            customer_project_id=None,
            event_id=event_id,
            reason_code=flowback.REASON_PROJECT_UNRESOLVABLE,
            reason_message=f"project reference '{body.projectRef}' does not resolve",
            correlation_id=correlation_id,
        )
        return "rejected", []
    project_id = str(project["id"])

    site_id: str | None = None
    if body.siteRef is not None:
        site = repository.get_site_by_code(
            conn, customer_project_id=project_id, site_code=body.siteRef
        )
        if site is None:
            _record_rejection(
                conn,
                system_id=system_id,
                external_ref=external_ref,
                customer_project_id=project_id,
                event_id=event_id,
                reason_code=flowback.REASON_SITE_UNRESOLVABLE,
                reason_message=(
                    f"site reference '{body.siteRef}' does not belong to the project"
                ),
                correlation_id=correlation_id,
            )
            return "rejected", []
        site_id = str(site["id"])

    # -- Match-first (D6): one record per (system id, external reference). --
    notification = _to_notification(
        body, system_id=system_id, external_ref=external_ref, event_kind=event_kind
    )
    row = repository.find_appointment_by_source(
        conn, source_system_id=system_id, source_external_ref=external_ref
    )
    record_state = _to_record_state(row) if row is not None else None
    outcome = flowback.apply_notification(record_state, notification)

    if outcome.kind == "reject":
        _record_rejection(
            conn,
            system_id=system_id,
            external_ref=external_ref,
            customer_project_id=project_id,
            event_id=event_id,
            reason_code=outcome.reason_code or "payload-invalid",
            reason_message=outcome.reason_message or "rejected flowback",
            correlation_id=correlation_id,
        )
        return "rejected", []

    if outcome.kind == "no-op":
        return "no-op", []

    actor = f"system:{system_id}"
    now = datetime.now(UTC)

    if outcome.kind == "apply-create":
        appointment_id = str(uuid_module.uuid4())
        transitions = [
            _transition_entry(
                from_status=None,
                to_status=outcome.initial_status or "initialized",
                at=now,
                by=actor,
            )
        ]
        created = repository.insert_flowback_appointment(
            conn,
            appointment_id=appointment_id,
            project_id=project_id,
            site_id=site_id,
            category=notification.category,
            description=notification.description,
            status=outcome.initial_status or "initialized",
            valid_for_start=notification.valid_for_start,  # type: ignore[arg-type]
            valid_for_end=notification.valid_for_end,  # type: ignore[arg-type]
            related_party=notification.related_party,
            related_place=notification.related_place or {},
            related_entity=[],
            transitions=transitions,
            created_by=actor,
            source_system_id=system_id,
            source_external_ref=external_ref,
        )
        # 7.2: the create event exactly once (first successful ingestion),
        # in the SAME transaction; the inbound correlation id is carried (D9
        # — the processing runs under use_correlation(inbound)).
        outbox = events.write_appointment_create_event(
            conn, row=created, base_path=BASE_PATH
        )
        return "created", [outbox]

    if outcome.kind == "apply-state-change":
        assert row is not None
        target = outcome.target_status or ""
        transitions = list(row.get("transitions") or []) + [
            _transition_entry(
                from_status=str(row["status"]),
                to_status=target,
                at=now,
                by=actor,
            )
        ]
        applied = repository.transition_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status=str(row["status"]),
            to_status=target,
            transitions=transitions,
            transitioned_at=now,
        )
        if not applied:
            # A concurrent application moved the state first — re-validate
            # against the committed state (the OCC-retry interaction: the
            # whole transaction re-runs on 40001/OC000; a stale rejection is
            # permanent).
            reloaded = repository.get_appointment_by_id(conn, str(row["id"]))
            if reloaded is None:  # pragma: no cover — loaded above
                raise domain.not_found("appointment", str(row["id"]))
            re_outcome = flowback.apply_notification(
                _to_record_state(reloaded), notification
            )
            if re_outcome.kind == "reject":
                _record_rejection(
                    conn,
                    system_id=system_id,
                    external_ref=external_ref,
                    customer_project_id=project_id,
                    event_id=event_id,
                    reason_code=re_outcome.reason_code or "payload-invalid",
                    reason_message=re_outcome.reason_message or "rejected flowback",
                    correlation_id=correlation_id,
                )
                return "rejected", []
            raise domain.service_unavailable()
        updated = repository.get_appointment_by_id(conn, str(row["id"])) or row
        outbox = events.write_appointment_state_change_event(conn, row=updated)
        return "state-changed", [outbox]

    # apply-reschedule: window/place/participants (no event — D9).
    assert row is not None
    applied = repository.patch_appointment(
        conn,
        appointment_id=str(row["id"]),
        from_status=str(row["status"]),
        category=(
            notification.category
            if notification.category is not None
            else row.get("category")
        ),
        description=(
            notification.description
            if notification.description is not None
            else row.get("description")
        ),
        valid_for_start=(
            notification.valid_for_start
            if notification.valid_for_start is not None
            else row["valid_for_start"]
        ),
        valid_for_end=(
            notification.valid_for_end
            if notification.valid_for_end is not None
            else row["valid_for_end"]
        ),
        related_party=(
            notification.related_party
            if notification.related_party
            else (row.get("related_party") or [])
        ),
        related_place=(
            notification.related_place
            if notification.related_place is not None
            else (row.get("related_place") or {})
        ),
        related_entity=list(row.get("related_entity") or []),
    )
    if not applied:
        raise domain.service_unavailable()
    return "rescheduled", []


def _transition_entry(
    *, from_status: str | None, to_status: str, at: datetime, by: str
) -> dict[str, Any]:
    """The delivered ``transitions`` entry builder (the appointments module's
    server-side provenance — ``by`` is the system actor marker here, never a
    payload value)."""
    return appointments.transition_entry(
        from_status=from_status, to_status=to_status, at=at, by=by
    )


def _record_rejection(
    conn: Any,
    *,
    system_id: str,
    external_ref: str,
    customer_project_id: str | None,
    event_id: str,
    reason_code: str,
    reason_message: str,
    correlation_id: str,
) -> None:
    """The rejection audit row (D10) — in the same transaction as the
    (non-)change. A unique violation on ``event_id`` (0120 — a redrive past
    the claim TTL) is caught and treated as the duplicate ack."""
    try:
        repository.insert_flowback_rejection(
            conn,
            source_system_id=system_id,
            source_external_ref=external_ref,
            customer_project_id=customer_project_id,
            event_id=event_id,
            reason_code=reason_code,
            reason_message=reason_message,
            correlation_id=correlation_id,
        )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505" or type(exc).__name__ == (
            "UniqueViolationError"
        ):
            _logger.info(
                "rejection row already exists for the event (duplicate redrive)",
                extra={"event_id": event_id, "reason_code": reason_code},
            )
            return
        raise


# --------------------------------------------------------------------------
# The message pipeline
# --------------------------------------------------------------------------


def _process(record: dict[str, Any]) -> tuple[str, str, str]:
    """Run one message; return ``(outcome, event_id, correlation_id)``.

    Raises for the caller to classify (permanent → ack; transient → release
    the claim + batch item failure → redelivery → DLQ after 5)."""
    try:
        body: Any = json.loads(record.get("body", ""))
    except (json.JSONDecodeError, TypeError):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body is not valid JSON",
        ) from None
    if not isinstance(body, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body must be a JSON object",
        )
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="EventBridge event carries no detail envelope",
        )
    data = detail.get("data")
    if not isinstance(data, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Envelope carries no data payload",
        )
    event_id = data.get("eventId")
    if not event_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Envelope carries no eventId",
        )
    event_type = str(detail.get("type", ""))
    correlation_id = str(detail.get("correlationid") or new_correlation_id())
    system_id = str(detail.get("systemid") or "")
    external_ref = str(detail.get("externalid") or "")

    if not event_type.startswith(_HUB_PREFIX):
        # Not a hub event on this channel: dedupe + log, no behavior.
        return "ignored", str(event_id), correlation_id

    # The claim BEFORE any side effect (design › LLD Entry 2 step 2); a
    # transient failure releases it below before raising (a post-fix redrive
    # reprocesses).
    if not _claim_or_skip(str(event_id)):
        return "duplicate", str(event_id), correlation_id

    try:
        with use_correlation(correlation_id):
            if event_type not in (_HUB_CREATE, _HUB_STATE_CHANGE):
                # An unknown future integration-hub type: deduped + logged,
                # no behavior (the delivered consumer's pattern).
                _logger.info(
                    "hub event received (no behavior)",
                    extra={"type": event_type, "system_id": system_id},
                )
                return "ignored", str(event_id), correlation_id

            if not system_id or not external_ref:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message="Envelope carries no systemid/externalid extensions",
                )

            # The PM-side closed model (defense in depth — a hub-published
            # event that still fails here is the payload-invalid rejection).
            try:
                event_body = FlowbackEventBody.model_validate(data.get("event") or {})
            except ValidationError as exc:
                _record_permanent_rejection(
                    system_id=system_id,
                    external_ref=external_ref,
                    event_id=str(event_id),
                    reason_code="payload-invalid",
                    reason_message=(
                        f"the event body fails the closed model: "
                        f"{exc.error_count()} error(s)"
                    ),
                    correlation_id=correlation_id,
                )
                return "rejected", str(event_id), correlation_id

            outcome = _run_ingestion(
                system_id=system_id,
                external_ref=external_ref,
                event_id=str(event_id),
                body=event_body,
                correlation_id=correlation_id,
                event_kind=("create" if event_type == _HUB_CREATE else "update"),
            )
            return outcome, str(event_id), correlation_id
    except Exception:
        # Transient: release the claim before raising (the delivered
        # pattern — a post-fix redrive reprocesses).
        _release_claim(str(event_id))
        raise


def _run_ingestion(
    *,
    system_id: str,
    external_ref: str,
    event_id: str,
    body: FlowbackEventBody,
    correlation_id: str,
    event_kind: str,
) -> str:
    """The OCC-retried ingestion transaction + the post-commit publish."""

    def work(conn: Any) -> tuple[str, list[Any]]:
        return _ingest(
            conn,
            system_id=system_id,
            external_ref=external_ref,
            event_id=event_id,
            body=body,
            correlation_id=correlation_id,
            event_kind=event_kind,
        )

    outcome, outbox_rows = db.transaction(work, provider=deps.get_provider())
    # Post-commit publish (the delivered path; never fatal — the sweeper
    # republishes and consumers dedupe on eventId).
    if outbox_rows:
        events.publish_rows(outbox_rows, provider=deps.get_provider())
    return outcome


def _record_permanent_rejection(
    *,
    system_id: str,
    external_ref: str,
    event_id: str,
    reason_code: str,
    reason_message: str,
    correlation_id: str,
) -> None:
    """A rejection recorded outside the ingestion transaction (the
    payload-invalid branch — the closed model failed before resolution)."""

    def work(conn: Any) -> None:
        _record_rejection(
            conn,
            system_id=system_id,
            external_ref=external_ref,
            customer_project_id=None,
            event_id=event_id,
            reason_code=reason_code,
            reason_message=reason_message,
            correlation_id=correlation_id,
        )

    try:
        db.transaction(work, provider=deps.get_provider())
    except Exception as exc:  # noqa: BLE001 — the rejection is permanent
        # regardless; the audit gap is a logged operational concern.
        _logger.warning(
            "flowback rejection audit write failed",
            extra={"event_id": event_id, "error_type": type(exc).__name__},
        )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: process each record; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "async")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        event_id: str | None = None
        message_correlation = new_correlation_id()
        try:
            # Best-effort pre-extraction for the logs (a malformed body is
            # classified by ``_process``, never here).
            try:
                detail = (json.loads(record.get("body", "")) or {}).get("detail")
                if isinstance(detail, dict):
                    data = detail.get("data")
                    if isinstance(data, dict) and data.get("eventId"):
                        event_id = str(data["eventId"])
                    if isinstance(detail.get("correlationid"), str):
                        message_correlation = detail["correlationid"]
            except (json.JSONDecodeError, TypeError, AttributeError, ValueError):
                pass
            outcome, event_id, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                # Permanent (malformed envelope): log + ack — retrying cannot
                # help.
                _logger.warning(
                    "message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "event_id": event_id,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("FlowbackOutcomes", "Count", 1)
                continue  # ack
            # Transient: the claim was already released inside ``_process``
            # before it raised; report the batch item failure (redelivery →
            # DLQ after 5).
            _logger.warning(
                "message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async",
                    "event_id": event_id,
                    "correlation_id": message_correlation,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_dimension("outcome", "failed-transient")
            _metrics.add_metric("FlowbackOutcomes", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "message processed",
            extra={
                "outcome": outcome,
                "entry": "async",
                "event_id": event_id,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("FlowbackOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
