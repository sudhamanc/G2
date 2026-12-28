"""EventSpecs, transactional outbox writes and the post-commit publish (task 5.1).

Exactly one event per lifecycle transition (a rule activation that retires its
predecessor emits two, **predecessor first**); none for create, attach/detach, a
dry run or a rejected change. Since add-reference-data-management, the
reference registry follows the same rule with its own semantics: exactly one
event per successful reference-data create/retirement
(:func:`write_reference_data_event` / :func:`publish_reference_data_event`),
none for content edits or rejections. The outbox row is written **inside the
same DSQL transaction** as the state change (through the sink the services
call), and each row is published right after commit through the hub boundary
(ADR-0001) with the dedicated M2M token; the sweeper republishes anything left
unpublished (at-least-once — consumers dedupe on ``eventId``).

Envelope invariants (``contracts/asyncapi/service-catalog.yaml``): ``type`` =
``galaxy.service-catalog.<Event>``, ``source`` = ``urn:galaxy:service-catalog``,
``subject`` = the resource **version** id, ``correlationid`` = the acting
request's id, **no** ``orderid``, ``data.eventId`` == envelope ``id`` == row id.

Retry safety: :class:`OutboxSink` registers as a repository unit-of-work listener,
so rows written by an OCC-aborted attempt are discarded before the retry and only
rows of the committed attempt are ever published.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
    Publisher,
)
from galaxy_common.observability import (
    get_correlation,
    new_correlation_id,
    setup_observability,
)

from service_catalog import deps
from service_catalog import repository as repo
from service_catalog.common import Doc

__all__ = [
    "ARCHETYPE_EVENT_TYPE",
    "COMPONENT",
    "MODIFIER_EVENT_TYPE",
    "OUTBOX_TABLE",
    "PROMOTION_EVENT_TYPE",
    "OutboxSink",
    "archetype_event",
    "modifier_event",
    "pattern_event",
    "promotion_event_spec",
    "publish_archetype_state_change_event",
    "publish_modifier_state_change_event",
    "publish_outbox_row",
    "publish_reference_data_event",
    "reference_data_event",
    "rule_event",
    "spec_event",
    "write_archetype_state_change_event",
    "write_modifier_state_change_event",
    "write_promotion_event",
    "write_reference_data_event",
    "write_rule_state_change_event",
    "write_spec_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

COMPONENT = "service-catalog"
OUTBOX_TABLE = "service_catalog_outbox"

#: The promotion TMF event type (add-catalog-effective-dates-and-promotion;
#: envelope ``type`` = ``galaxy.service-catalog.PromotionStateChangeEvent``).
#: Subject = the promotion request id; ``correlationid`` present, **no**
#: ``orderid``; written in the same transaction as every promotion state change.
PROMOTION_EVENT_TYPE = "PromotionStateChangeEvent"

#: The registry TMF event types (add-archetype-registry; envelope ``type`` =
#: ``galaxy.service-catalog.ArchetypeStateChangeEvent`` /
#: ``galaxy.service-catalog.ModifierStateChangeEvent``; ``source`` =
#: ``urn:galaxy:service-catalog``). Subject = the definition id;
#: ``correlationid`` present, **no** ``orderid``; written in the same
#: transaction as create or retirement; zero on content edits, rejections,
#: resolution and seeding.
ARCHETYPE_EVENT_TYPE = "ArchetypeStateChangeEvent"
MODIFIER_EVENT_TYPE = "ModifierStateChangeEvent"


def spec_event(spec: Doc, *, new_status: str | None = None) -> EventSpec:
    """``ServiceSpecificationStateChangeEvent`` for a spec in its new state.

    ``new_status`` overrides the dict's ``lifecycle_status`` when given — the
    promotion apply passes the predecessor's post-retirement status explicitly
    (its dict was loaded before the retire), mirroring product-catalog's
    ``write_state_change_event(new_status=...)`` (TEST-CAT-3, board m-2409).
    """
    return EventSpec(
        component=COMPONENT,
        event_type="ServiceSpecificationStateChangeEvent",
        subject=spec["id"],
        event={
            "serviceSpecification": {
                "id": spec["id"],
                "name": spec["name"],
                "version": spec["version_number"],
                "familyName": spec["family_name"],
                "serviceRole": spec["service_role"],
                "lifecycleStatus": (
                    new_status if new_status is not None else spec["lifecycle_status"]
                ),
            }
        },
        order_id=None,
    )


def rule_event(rule: Doc, *, new_status: str | None = None) -> EventSpec:
    """``DecompositionRuleStateChangeEvent`` for a rule in its new state.

    ``new_status`` overrides the dict's ``lifecycle_status`` when given (the
    promotion apply passes the predecessor's post-retirement status explicitly;
    TEST-CAT-3, board m-2409).
    """
    return EventSpec(
        component=COMPONENT,
        event_type="DecompositionRuleStateChangeEvent",
        subject=rule["id"],
        event={
            "decompositionRule": {
                "id": rule["id"],
                "productSpecificationVersionId": rule["product_spec_id"],
                "versionNumber": rule["version_number"],
                "lifecycleStatus": (
                    new_status if new_status is not None else rule["lifecycle_status"]
                ),
            }
        },
        order_id=None,
    )


def pattern_event(pattern: Doc) -> EventSpec:
    """``FulfillmentPatternStateChangeEvent`` for a pattern in its new state."""
    return EventSpec(
        component=COMPONENT,
        event_type="FulfillmentPatternStateChangeEvent",
        subject=pattern["id"],
        event={
            "fulfillmentPattern": {
                "id": pattern["id"],
                "serviceSpecificationId": pattern["spec_id"],
                "versionNumber": pattern["version_number"],
                "lifecycleStatus": pattern["lifecycle_status"],
            }
        },
        order_id=None,
    )


def reference_data_event(entry: Doc) -> EventSpec:
    """``ReferenceDataStateChangeEvent`` (add-reference-data-management).

    Published exactly once per successful reference-data create (status
    ``active``) and retirement (status ``retired``); content edits and every
    rejection publish nothing. ``order_id`` is ``None`` — a non-order event,
    so the ``orderid`` extension is omitted.
    """
    return EventSpec(
        component=COMPONENT,
        event_type="ReferenceDataStateChangeEvent",
        subject=entry["id"],
        event={
            "referenceData": {
                "id": entry["id"],
                "type": entry["type"],
                "code": entry["code"],
                "name": entry["name"],
                "status": entry["status"],
            }
        },
        order_id=None,
    )


def write_reference_data_event(
    conn: Executor,
    *,
    entry_id: str,
    type_: str,
    code: str,
    name: str,
    status: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the reference-data outbox row **inside the caller's transaction**.

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit.
    """
    spec = reference_data_event(
        {
            "id": entry_id,
            "type": type_,
            "code": code,
            "name": name,
            "status": status,
        }
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def publish_reference_data_event(row: OutboxRow) -> None:
    """Publish the committed reference-data row after the transaction; never
    raises.

    On success the row is marked published with a conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row stays
    unpublished and the hub sweeper recovers it; the API response is unaffected
    (the change already committed).
    """
    publisher = deps.get_publisher()
    if publisher is None:
        _logger.warning(
            "no hub publisher configured; the sweeper will publish",
            extra={"eventId": row.id},
        )
        return
    try:
        publisher.publish(row.envelope)
    except HubPublishError as exc:
        _logger.warning(
            "hub publish failed; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "status": exc.status},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return
    except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
        _logger.warning(
            "hub publish errored; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return

    try:
        db.transaction(
            lambda conn: repo.mark_outbox_published(conn, row.id),
            provider=deps.get_provider(),
        )
    except Exception as exc:  # noqa: BLE001 — marking is best-effort
        _logger.warning(
            "outbox publish marking failed; the sweeper will republish "
            "(consumers dedupe on eventId)",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )


# --------------------------------------------------------------------------
# Registry events (add-archetype-registry task 5.2)
# --------------------------------------------------------------------------


def archetype_event(archetype: Doc) -> EventSpec:
    """``ArchetypeStateChangeEvent`` for an archetype definition in its new state.

    Published exactly once per successful create (status ``active``) and
    retirement (status ``retired``); content edits, rejections, resolution and
    seeding publish nothing. ``order_id`` is ``None`` — a non-order event, so
    the ``orderid`` extension is omitted. The payload names only ``id``,
    ``code``, the optional ``name`` and ``status`` (contract › asyncapi ›
    ArchetypeStateChange).
    """
    payload: dict[str, Any] = {"id": archetype["id"], "code": archetype["code"]}
    name = archetype.get("name")
    if name is not None:
        payload["name"] = name
    payload["status"] = archetype["status"]
    return EventSpec(
        component=COMPONENT,
        event_type=ARCHETYPE_EVENT_TYPE,
        subject=archetype["id"],
        event={"archetype": payload},
        order_id=None,
    )


def modifier_event(modifier: Doc) -> EventSpec:
    """``ModifierStateChangeEvent`` for a modifier definition in its new state.

    Published exactly once per successful create (status ``active``) and
    retirement (status ``retired``); content edits, rejections, resolution and
    seeding publish nothing. ``order_id`` is ``None`` — a non-order event, so
    the ``orderid`` extension is omitted. The payload names only ``id``,
    ``code``, the optional ``name`` and ``status`` (contract › asyncapi ›
    ModifierStateChange).
    """
    payload: dict[str, Any] = {"id": modifier["id"], "code": modifier["code"]}
    name = modifier.get("name")
    if name is not None:
        payload["name"] = name
    payload["status"] = modifier["status"]
    return EventSpec(
        component=COMPONENT,
        event_type=MODIFIER_EVENT_TYPE,
        subject=modifier["id"],
        event={"modifier": payload},
        order_id=None,
    )


def write_archetype_state_change_event(
    conn: Executor,
    *,
    archetype_id: str,
    code: str,
    status: str,
    correlation_id: str,
    name: str | None = None,
) -> OutboxRow:
    """Write the archetype outbox row **inside the caller's transaction**.

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit. Written only on create and retirement — content
    edits and rejections call nothing.
    """
    spec = archetype_event(
        {
            "id": archetype_id,
            "code": code,
            "name": name,
            "status": status,
        }
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_modifier_state_change_event(
    conn: Executor,
    *,
    modifier_id: str,
    code: str,
    status: str,
    correlation_id: str,
    name: str | None = None,
) -> OutboxRow:
    """Write the modifier outbox row **inside the caller's transaction**.

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit. Written only on create and retirement — content
    edits and rejections call nothing.
    """
    spec = modifier_event(
        {
            "id": modifier_id,
            "code": code,
            "name": name,
            "status": status,
        }
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def publish_archetype_state_change_event(row: OutboxRow) -> None:
    """Publish the committed archetype row after the transaction; never raises.

    Publish failures (``HubPublishError`` or any transport error) and marking
    failures are absorbed: the row stays unpublished and the hub sweeper
    recovers it, so the API response is unaffected (the change already
    committed).
    """
    publish_outbox_row(row)


def publish_modifier_state_change_event(row: OutboxRow) -> None:
    """Publish the committed modifier row after the transaction; never raises.

    Publish failures (``HubPublishError`` or any transport error) and marking
    failures are absorbed: the row stays unpublished and the hub sweeper
    recovers it, so the API response is unaffected (the change already
    committed).
    """
    publish_outbox_row(row)


# --------------------------------------------------------------------------
# Promotion events (add-catalog-effective-dates-and-promotion tasks 7.1-7.3)
# --------------------------------------------------------------------------


def promotion_event_spec(
    *,
    request_id: str,
    source_type: str,
    family_key: str,
    source_version_id: str,
    target_environment: str,
    state: str,
    requester_id: str,
    approver_id: str | None = None,
    applied_version_id: str | None = None,
    rollback_point_version_id: str | None = None,
) -> EventSpec:
    """Build the ``PromotionStateChangeEvent`` EventSpec (design › Events).

    ``subject`` = the promotion request id; ``order_id`` is ``None`` — a
    non-order event, so the ``orderid`` extension is omitted. The payload is a
    subset of the ``PromotionRequest`` resource (contract › asyncapi ›
    PromotionStateChange), carrying the ``sourceType`` discriminator.
    """
    promotion_request: dict[str, Any] = {
        "id": request_id,
        "sourceType": source_type,
        "familyKey": family_key,
        "sourceVersionId": source_version_id,
        "targetEnvironment": target_environment,
        "state": state,
        "requesterId": requester_id,
    }
    if approver_id is not None:
        promotion_request["approverId"] = approver_id
    if applied_version_id is not None:
        promotion_request["appliedVersionId"] = applied_version_id
    if rollback_point_version_id is not None:
        promotion_request["rollbackPointVersionId"] = rollback_point_version_id
    return EventSpec(
        component=COMPONENT,
        event_type=PROMOTION_EVENT_TYPE,
        subject=request_id,
        event={"promotionRequest": promotion_request},
        order_id=None,
    )


def write_promotion_event(
    conn: Executor,
    *,
    request_id: str,
    source_type: str,
    family_key: str,
    source_version_id: str,
    target_environment: str,
    state: str,
    requester_id: str,
    approver_id: str | None = None,
    applied_version_id: str | None = None,
    rollback_point_version_id: str | None = None,
    correlation_id: str,
) -> OutboxRow:
    """Write the promotion outbox row **inside the caller's transaction**.

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit."""
    spec = promotion_event_spec(
        request_id=request_id,
        source_type=source_type,
        family_key=family_key,
        source_version_id=source_version_id,
        target_environment=target_environment,
        state=state,
        requester_id=requester_id,
        approver_id=approver_id,
        applied_version_id=applied_version_id,
        rollback_point_version_id=rollback_point_version_id,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_spec_state_change_event(
    conn: Executor, spec: Doc, *, correlation_id: str, new_status: str | None = None
) -> OutboxRow:
    """Write a ``ServiceSpecificationStateChangeEvent`` outbox row for a spec
    version in its current state (the promotion apply/rollback tail).

    ``new_status`` overrides the dict's ``lifecycle_status`` when given — the
    promotion apply passes the retired predecessor's status explicitly because
    its dict was loaded before the retire (TEST-CAT-3, board m-2409)."""
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec_event(spec, new_status=new_status), correlation_id=correlation_id
    )


def write_rule_state_change_event(
    conn: Executor, rule: Doc, *, correlation_id: str, new_status: str | None = None
) -> OutboxRow:
    """Write a ``DecompositionRuleStateChangeEvent`` outbox row for a rule
    version in its current state (the promotion apply/rollback tail).

    ``new_status`` overrides the dict's ``lifecycle_status`` when given — the
    promotion apply passes the retired predecessor's status explicitly because
    its dict was loaded before the retire (TEST-CAT-3, board m-2409)."""
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, rule_event(rule, new_status=new_status), correlation_id=correlation_id
    )


def publish_outbox_row(row: OutboxRow) -> None:
    """Publish a committed outbox row after the transaction; never raises.

    On success the row is marked published with a conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row stays
    unpublished and the hub sweeper recovers it; the caller's response is
    unaffected (the change already committed)."""
    publisher = deps.get_publisher()
    if publisher is None:
        _logger.warning(
            "no hub publisher configured; the sweeper will publish",
            extra={"eventId": row.id},
        )
        return
    try:
        publisher.publish(row.envelope)
    except HubPublishError as exc:
        _logger.warning(
            "hub publish failed; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "status": exc.status},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return
    except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
        _logger.warning(
            "hub publish errored; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return

    try:
        db.transaction(
            lambda conn: repo.mark_outbox_published(conn, row.id),
            provider=deps.get_provider(),
        )
    except Exception as exc:  # noqa: BLE001 — marking is best-effort
        _logger.warning(
            "outbox publish marking failed; the sweeper will republish "
            "(consumers dedupe on eventId)",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )


class OutboxSink:
    """Writes outbox rows in the caller's transaction and publishes them after commit.

    One instance per request (it holds the rows of the in-flight unit of work).
    Implements both :class:`~service_catalog.common.TransitionSink` and
    :class:`~service_catalog.repository.UnitListener`.
    """

    def __init__(
        self,
        *,
        publisher: Callable[[], Publisher | None],
        provider: ConnectionProvider | None,
        correlation_id: Callable[[], str | None] | None = None,
    ) -> None:
        self._writer = OutboxWriter(table=OUTBOX_TABLE)
        self._publisher = publisher
        self._provider = provider
        self._correlation_id = correlation_id or _current_correlation_id
        self._pending: list[OutboxRow] = []

    # -- TransitionSink: called inside the unit of work -------------------------

    def _write(self, conn: Executor, spec: EventSpec) -> None:
        correlation = self._correlation_id() or new_correlation_id()
        self._pending.append(self._writer.write(conn, spec, correlation_id=correlation))

    def spec_transition(self, conn: Executor, spec: Doc, previous: str) -> None:
        self._write(conn, spec_event(spec))

    def pattern_transition(self, conn: Executor, pattern: Doc, previous: str) -> None:
        self._write(conn, pattern_event(pattern))

    def rule_transition(self, conn: Executor, rule: Doc, previous: str) -> None:
        self._write(conn, rule_event(rule))

    # -- UnitListener ---------------------------------------------------------------

    def attempt_started(self) -> None:
        self._pending.clear()

    def aborted(self) -> None:
        self._pending.clear()

    def committed(self) -> None:
        """Publish the committed rows in write order; never raises."""
        rows, self._pending = self._pending, []
        for row in rows:
            self._publish(row)

    def _publish(self, row: OutboxRow) -> None:
        try:
            publisher = self._publisher()
            if publisher is None:
                _logger.warning(
                    "no hub publisher configured; the sweeper will publish",
                    extra={"eventId": row.id},
                )
                return
            publisher.publish(row.envelope)
        except HubPublishError as exc:
            _logger.warning(
                "hub publish failed; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "status": exc.status},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            return
        except Exception as exc:  # noqa: BLE001 - a publish failure never fails the request
            _logger.warning(
                "hub publish errored; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            return
        try:
            db.transaction(
                lambda conn: repo.mark_outbox_published(conn, row.id),
                provider=self._provider,
            )
        except Exception as exc:  # noqa: BLE001 - marking is best effort (consumers dedupe)
            _logger.warning(
                "outbox publish marking failed; the sweeper will republish",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )


def _current_correlation_id() -> str | None:
    context = get_correlation()
    return context.correlation_id if context else None
