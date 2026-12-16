"""The shared post-commit outbox publish tail (ADR-0032).

``galaxy_common.events`` owns the in-transaction phase (envelope, the
fail-closed ``assert_no_secrets`` guard, the atomic outbox INSERT); this
module owns the post-commit phase — the publish loop that was duplicated
(and drifted) across ten emitters. One shared implementation means the
recovery contract (at-least-once, consumer dedupe on ``eventId``, publish
failure never fatal, sweeper republish, quarantine after 5) is structurally
identical everywhere: drift becomes impossible, not just unlikely.

Per-component wiring reduces to an irreducible, logic-free
:class:`OutboxBinding` — the three per-component configuration values
(the registry table name, the publisher factory, an optional default
connection provider) and nothing else.

The tail keeps at-least-once semantics and adds **no** idempotency layer of
its own: idempotency is consumer-side (dedupe on ``eventId``; envelope ``id``
== row id) and the conditional mark makes publisher/sweeper races
effect-free. Tail logs carry ``eventId``/``status``/``error_type`` only —
never the envelope or payload — through the ``setup_observability()``
logger, so ``CorrelationFilter`` stamps ``correlation_id`` on every record
(AGENTS.md §8.5) and ``RedactionFilter`` applies (§8.6).

Import rule: ``events.py`` never imports this module — no cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    safe_identifier,
    transaction,
    update_from,
)
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
    Publisher,
)
from galaxy_common.observability import setup_observability

__all__ = ["OutboxBinding", "mark_outbox_published"]

# Module-level observability (same pattern as every service events.py):
# CorrelationFilter + RedactionFilter attached; the metrics namespace is
# POWERTOOLS_METRICS_NAMESPACE ("Galaxy" in Lambda), so the PublishFailures
# metric lands where the existing hub alarm already watches.
_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics


def mark_outbox_published(conn: Executor, row_id: str, table: str) -> None:
    """The conditional mark, composed through the validated helper
    (dogfooded from day one). SQL text is byte-identical to the ten deleted
    repository copies::

        UPDATE <table> SET published_at = now() WHERE id = %s AND published_at IS NULL

    ``table`` is validated by :func:`~galaxy_common.db.update_from` →
    :func:`~galaxy_common.db.safe_identifier` on **every call** (fail-closed
    ``ValueError``); ``row_id`` is always a bound parameter — the two
    injection-style tests (service-catalog ``EVIL``, orchestration
    ``hostile``) guard this shared statement. The event-hub sweeper keeps
    its own copy of the statement (recovery owner, out of scope per
    board m-1483 D1); the texts are identical.
    """
    conn.execute(
        update_from(
            table,
            set_fragments=("published_at = now()",),
            where=("id = %s", "published_at IS NULL"),
        ),
        (row_id,),
    )


@dataclass(frozen=True)
class OutboxBinding:
    """One component's wiring of the shared outbox tail — the three
    irreducible per-component values and nothing else (no logic lives here
    to drift)."""

    #: Registry key, e.g. ``"product_ordering_outbox"`` (the
    #: ``GALAXY_OUTBOX_TABLES`` name the hub sweeper iterates).
    table: str
    #: FACTORY, resolved per publish call — service tests swap the ``deps``
    #: seam between calls, and service-catalog's publisher may be ``None``.
    publisher: Callable[[], Publisher | None]
    #: Optional default connection provider (service-catalog's sink carries
    #: one); ``None`` → ``db.transaction`` builds the env-default provider.
    provider_default: ConnectionProvider | None = None
    _writer: OutboxWriter = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Fail closed at construction — the same validation OutboxWriter's
        # __init__ performs, so a bad registry key can never reach SQL text
        # (and fails at import time, the same moment it fails today). Uses
        # the § B helper: the message never echoes the rejected value.
        safe_identifier(self.table)
        object.__setattr__(self, "_writer", OutboxWriter(self.table))

    def write(
        self, conn: Executor, spec: EventSpec, *, correlation_id: str
    ) -> OutboxRow:
        """Thin pass-through to the owned writer: identical fail-closed
        ``assert_no_secrets`` semantics (runs BEFORE any row is written),
        identical envelope/row-id behavior. No new behavior."""
        return self._writer.write(conn, spec, correlation_id=correlation_id)

    def publish(
        self, rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None = None
    ) -> None:
        """The canonical post-commit tail. Never raises — every failure mode
        is absorbed, logged and (for publish failures) metriced; the API
        response is unaffected (the state change already committed).

        Per row, in write order:

        1. Resolve the publisher (factory call). ``None`` → warn-log "no hub
           publisher configured; the sweeper will publish", skip the row
           (service-catalog's canonical behavior, made uniform); NO metric.
        2. ``publisher.publish(row.envelope)``.
           - ``HubPublishError`` → warn-log (``eventId``, ``status``) +
             ``PublishFailures`` metric + continue to the next row.
           - any other exception → warn-log (``eventId``, ``error_type``) +
             ``PublishFailures`` metric + continue.
        3. On success: the conditional mark in **its own** transaction — one
           small transaction per row, exactly as the canonical tails do
           (batching the marks would change the OCC/race shape; behavior
           preservation wins). Marking failure → warn-log + absorb (the
           sweeper republishes; consumers dedupe).
        4. One failing row never blocks later rows.
        """
        effective = provider if provider is not None else self.provider_default
        for row in rows:
            publisher = self.publisher()  # factory, resolved per row
            if publisher is None:
                _logger.warning(
                    "no hub publisher configured; the sweeper will publish",
                    extra={"eventId": row.id},
                )
                continue
            try:
                publisher.publish(row.envelope)
            except HubPublishError as exc:
                _logger.warning(
                    "hub publish failed; the outbox sweeper will recover the row",
                    extra={"eventId": row.id, "status": exc.status},
                )
                _metrics.add_metric("PublishFailures", "Count", 1)
                continue
            except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
                _logger.warning(
                    "hub publish errored; the outbox sweeper will recover the row",
                    extra={"eventId": row.id, "error_type": type(exc).__name__},
                )
                _metrics.add_metric("PublishFailures", "Count", 1)
                continue

            # Publish succeeded → conditional mark in its OWN transaction
            # (per row, exactly as the canonical tails do today).
            def work(conn: Executor, row_id: str = row.id) -> None:
                mark_outbox_published(conn, row_id, self.table)

            try:
                transaction(work, provider=effective)
            except Exception as exc:  # noqa: BLE001 — marking is best-effort
                _logger.warning(
                    "outbox publish marking failed; the sweeper will republish "
                    "(consumers dedupe on eventId)",
                    extra={"eventId": row.id, "error_type": type(exc).__name__},
                )
            # Loop continues: one failing row never blocks later rows.
