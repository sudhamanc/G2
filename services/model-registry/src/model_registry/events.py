"""Event publication: EventSpec construction and the outbox → publish
ordering (design §7, D9 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per profile or
binding mutation. The outbox row is written **inside the same DSQL
transaction** as the mutation (:class:`~galaxy_common.events.OutboxWriter`,
``assert_no_secrets`` guarding the full envelope **before** the row is
written — fail closed, T-6), then published right after commit through the
hub publish boundary (ADR-0001) with the dedicated M2M token
(:mod:`model_registry.m2m`). Publication is **at-least-once**: on
``HubPublishError`` the mutation is unaffected (already committed), a
``PublishFailures`` metric is recorded, and the hub sweeper republishes the
row. Consumers dedupe on ``eventId`` (== envelope ``id`` == outbox row id).

Envelope invariants (contracts/asyncapi/model-registry.yaml):
``type = galaxy.model-registry.<TmfEventType>``, ``source =
urn:galaxy:model-registry``, ``subject`` = the affected resource id (the
**profile** id / the **binding** id), ``correlationid`` = the mutation's
correlation id (T-11), **no ``orderid``** (non-order events),
``data.eventId`` == envelope ``id``. Neither event ever contains a
credential value.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import setup_observability

from model_registry import deps, repository
from model_registry.config import BASE_PATH

__all__ = [
    "AGENT_MODEL_BINDING_CHANGE",
    "COMPONENT",
    "MODEL_PROFILE_STATE_CHANGE",
    "OUTBOX_TABLE",
    "binding_change_spec",
    "outbox_table",
    "profile_state_change_spec",
    "publish_rows",
    "write_binding_event",
    "write_profile_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "model-registry"


def outbox_table() -> str:
    """The component's outbox table (``GALAXY_OUTBOX_TABLE``; design §11).

    The stack sets the env var (design §2; the table joins the hub sweeper's
    ``GALAXY_OUTBOX_TABLES`` registry — Migration Plan §4); the constant is
    the default (the sweeper's registry iterates the same name)."""
    return os.environ.get("GALAXY_OUTBOX_TABLE", "model_registry_outbox")


#: The component-prefixed outbox table this writer publishes to.
OUTBOX_TABLE = outbox_table()

#: The two event types (contracts/asyncapi/model-registry.yaml).
MODEL_PROFILE_STATE_CHANGE = "ModelProfileStateChangeEvent"
AGENT_MODEL_BINDING_CHANGE = "AgentModelBindingChangeEvent"

#: The writer for this component's outbox table (validated table name).
_writer = OutboxWriter(OUTBOX_TABLE)


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def profile_state_change_spec(
    *, row: dict[str, Any], change_type: str, actor: str
) -> EventSpec:
    """``ModelProfileStateChangeEvent`` — the changed ``modelProfile``
    identity, its new state (for a deletion, the last state before removal),
    the change kind and the acting principal. ``subject`` = the profile id;
    **no ``orderid``** (non-order event). Never a credential value."""
    resource_id = str(row["id"])
    return EventSpec(
        component=COMPONENT,
        event_type=MODEL_PROFILE_STATE_CHANGE,
        subject=resource_id,
        event={
            "modelProfile": {
                "id": resource_id,
                "href": f"{BASE_PATH}/modelProfile/{resource_id}",
                "@type": "ModelProfile",
                "name": str(row["name"]),
                "state": str(row["state"]),
                "changeType": change_type,
                "actor": actor,
            }
        },
        order_id=None,
    )


def binding_change_spec(
    *,
    row: dict[str, Any],
    previous_profile_name: str | None,
    profile_name: str | None,
    change_type: str,
    actor: str,
) -> EventSpec:
    """``AgentModelBindingChangeEvent`` — the agent, the old and new profile
    names, the change kind and the acting principal. ``subject`` = the
    binding id; **no ``orderid``**. ``previousProfileName`` is null for a
    create; ``profileName`` is null for a removal."""
    resource_id = str(row["id"])
    return EventSpec(
        component=COMPONENT,
        event_type=AGENT_MODEL_BINDING_CHANGE,
        subject=resource_id,
        event={
            "agentModelBinding": {
                "id": resource_id,
                "href": f"{BASE_PATH}/agentModelBinding/{resource_id}",
                "@type": "AgentModelBinding",
                "agent": str(row["agent"]),
                "previousProfileName": previous_profile_name,
                "profileName": profile_name,
                "changeType": change_type,
                "actor": actor,
            }
        },
        order_id=None,
    )


# --------------------------------------------------------------------------
# Same-transaction outbox writes (design §7, D9)
# --------------------------------------------------------------------------


def write_profile_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    change_type: str,
    actor: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``ModelProfileStateChangeEvent`` outbox row **inside the
    caller's transaction** (same connection as the mutation). The full
    envelope is guarded by ``assert_no_secrets`` before the row is written
    (fail closed — T-6)."""
    return _writer.write(
        conn,
        profile_state_change_spec(row=row, change_type=change_type, actor=actor),
        correlation_id=correlation_id,
    )


def write_binding_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    previous_profile_name: str | None,
    profile_name: str | None,
    change_type: str,
    actor: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``AgentModelBindingChangeEvent`` outbox row **inside the
    caller's transaction**."""
    return _writer.write(
        conn,
        binding_change_spec(
            row=row,
            previous_profile_name=previous_profile_name,
            profile_name=profile_name,
            change_type=change_type,
            actor=actor,
        ),
        correlation_id=correlation_id,
    )


# --------------------------------------------------------------------------
# Post-commit publish ordering (failure absorbed — the sweeper recovers)
# --------------------------------------------------------------------------


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed rows after the transaction; never raise.

    On success each row is marked published with the conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row
    stays unpublished and the hub sweeper recovers it; the mutation is
    unaffected (it already committed).
    """
    publisher = deps.get_publisher()
    for row in rows:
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

        def work(conn: Executor, row_id: str = row.id) -> None:
            repository.mark_outbox_published(conn, row_id)

        try:
            db.transaction(work, provider=provider)
        except Exception as exc:  # noqa: BLE001 — marking is best-effort
            _logger.warning(
                "outbox publish marking failed; the sweeper will republish "
                "(consumers dedupe on eventId)",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
