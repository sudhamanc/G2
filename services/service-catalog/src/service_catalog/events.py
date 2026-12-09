"""EventSpecs, transactional outbox writes and the post-commit publish (task 5.1).

Exactly one event per lifecycle transition (a rule activation that retires its
predecessor emits two, **predecessor first**); none for create, attach/detach, a
dry run or a rejected change. The outbox row is written **inside the same DSQL
transaction** as the state change (through the sink the services call), and each
row is published right after commit through the hub boundary (ADR-0001) with the
dedicated M2M token; the sweeper republishes anything left unpublished
(at-least-once — consumers dedupe on ``eventId``).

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

from service_catalog import repository as repo
from service_catalog.common import Doc

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "OutboxSink",
    "pattern_event",
    "rule_event",
    "spec_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

COMPONENT = "service-catalog"
OUTBOX_TABLE = "service_catalog_outbox"


def spec_event(spec: Doc) -> EventSpec:
    """``ServiceSpecificationStateChangeEvent`` for a spec in its new state."""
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
                "lifecycleStatus": spec["lifecycle_status"],
            }
        },
        order_id=None,
    )


def rule_event(rule: Doc) -> EventSpec:
    """``DecompositionRuleStateChangeEvent`` for a rule in its new state."""
    return EventSpec(
        component=COMPONENT,
        event_type="DecompositionRuleStateChangeEvent",
        subject=rule["id"],
        event={
            "decompositionRule": {
                "id": rule["id"],
                "productSpecificationVersionId": rule["product_spec_id"],
                "versionNumber": rule["version_number"],
                "lifecycleStatus": rule["lifecycle_status"],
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
