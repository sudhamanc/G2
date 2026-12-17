"""The product-ordering audit-trail writer (add-entity-audit-trail, design ›
Workflows 6 / Handlers hook table).

One module-level :class:`~galaxy_common.audit.AuditWriter` against this
component's ``audit_record`` table, plus the actor helpers the write hooks
use:

- :func:`actor_for` — the actor of an HTTP command path, resolved from the
  **verified** caller (never a caller-writable header; threat-model T-5).
- :func:`async_actor` — the actor of the JWT-less async intake consumer: the
  configured submitting-system identity (``GALAXY_ASYNC_INTAKE_SYSTEM_ID``,
  a deploy-time constant — the intake queue is structurally pinned to the CPQ
  simulator's IAM role), falling back to the component id. **Never anonymous**
  (design D8, threat-model T-5/S-1).
- :func:`write` — build an :class:`~galaxy_common.audit.AuditEntry` and insert
  it on the caller's connection (the same DSQL transaction as the state
  change). The shared writer runs redact → ``assert_no_secrets`` →
  parameterized INSERT (fail closed: a secret-shaped value aborts the whole
  state-change transaction — no silent audit gap, nothing at rest).

Every hook is one :func:`write` call inside an existing OCC-guarded
transaction (the intake ``reject`` entry is the one deliberate exception — a
rejected order is never stored, so its entry rides its own short transaction
inside the idempotent handler body, m-1555 item 2). The vocabulary
(``entity_type`` / ``action``) is the component's CHECK enum, validated by the
writer before any SQL. Entries never enter the outbox and are never published
(the trail is not an event).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.audit import (
    PRODUCT_ORDERING_ACTIONS,
    PRODUCT_ORDERING_ENTITY_TYPES,
    ActorType,
    AuditEntry,
    AuditWriter,
    resolve_actor,
)
from galaxy_common.auth import Caller
from galaxy_common.db import Executor

from product_ordering.events import COMPONENT

__all__ = [
    "AUDIT_TABLE",
    "actor_for",
    "async_actor",
    "system_actor",
    "write",
]

#: This component's audit table (the DDL replicates the shared shape —
#: ADR-0021; the writer validates the identifier, design › Configuration).
AUDIT_TABLE = "audit_record"

#: The environment constant naming the async intake submitting system (the
#: CPQ simulator's registered identity; deploy-time constant, never a
#: caller-writable header or message attribute — design › Configuration).
ASYNC_INTAKE_SYSTEM_ID_ENV = "GALAXY_ASYNC_INTAKE_SYSTEM_ID"

#: The component's audit writer — table + CHECK vocabularies are code
#: constants (a misconfiguration cannot point it elsewhere or accept an
#: out-of-vocabulary entry).
_writer = AuditWriter(
    AUDIT_TABLE,
    entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
    actions=PRODUCT_ORDERING_ACTIONS,
)


def system_actor() -> tuple[str, ActorType]:
    """The component/``system`` actor for an internal step (no JWT). Never
    anonymous (design D8)."""
    return resolve_actor(None, component=COMPONENT)


def actor_for(caller: Caller | None) -> tuple[str, ActorType]:
    """The actor of one HTTP command path — resolved from the **verified**
    caller (``user`` → ``(sub, human)``, ``client`` → ``(client_id,
    system)``); ``None`` (an internal step) falls back to the component/
    ``system``. Never a caller-writable header (threat-model T-5)."""
    return resolve_actor(caller, component=COMPONENT)


def async_actor() -> tuple[str, ActorType]:
    """The actor of the JWT-less async intake consumer — the configured
    submitting-system identity (``GALAXY_ASYNC_INTAKE_SYSTEM_ID``), falling
    back to the component id when unset. **Never anonymous** (design D8,
    threat-model T-5/S-1: the value is a deploy-time constant, the queue is
    structurally pinned to the CPQ simulator's IAM role)."""
    fallback = os.environ.get(ASYNC_INTAKE_SYSTEM_ID_ENV, "") or None
    return resolve_actor(None, component=COMPONENT, fallback=fallback)


def write(
    conn: Executor,
    *,
    entity_type: str,
    entity_id: str,
    action: str,
    actor: tuple[str, ActorType],
    correlation_id: str,
    order_id: str | None = None,
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    """Write one audit entry on ``conn`` (the caller's transaction).

    The shared writer validates the vocabulary, redacts PII-classified keys
    (both sides, any depth), runs the fail-closed secret guard and issues the
    parameterized INSERT — a ``SecretLeakError`` aborts the whole state-change
    transaction (threat-model I-4)."""
    actor_id, actor_type = actor
    entry = AuditEntry(
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        actor_id=actor_id,
        actor_type=actor_type,
        correlation_id=correlation_id,
        order_id=order_id,
        old_values=old_values or {},
        new_values=new_values or {},
        context=context or {},
    )
    _writer.write(conn, entry)
