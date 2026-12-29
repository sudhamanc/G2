"""The project-management audit-trail writer (add-entity-audit-trail, design ›
Workflows 7 / Handlers hook table).

One module-level :class:`~galaxy_common.audit.AuditWriter` against this
component's ``project_audit_record`` table, plus the actor helpers the write
hooks use:

- :func:`actor_for` — the actor of an HTTP command path, resolved from the
  **verified** caller (never a caller-writable header; threat-model T-5). The
  delivered PM "a write is never attributed to nobody" rule extends to entries
  (design D8): a missing principal is a 401, never ``"anonymous"``.
- :func:`system_actor` — the component/``system`` actor for the event-driven
  consumer projection path (no JWT).
- :func:`write` — build an :class:`~galaxy_common.audit.AuditEntry` and insert
  it on the caller's connection (the same DSQL transaction as the state
  change). The shared writer runs redact → ``assert_no_secrets`` →
  parameterized INSERT (fail closed).

Every hook is one :func:`write` call inside an existing OCC-guarded
transaction. The vocabulary (``entity_type`` / ``action``) is the component's
CHECK enum, validated by the writer before any SQL. Entries never enter the
outbox and are never published (the trail is not an event).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.audit import (
    PROJECT_MANAGEMENT_ACTIONS,
    PROJECT_MANAGEMENT_ENTITY_TYPES,
    ActorType,
    AuditEntry,
    AuditWriter,
    resolve_actor,
)
from galaxy_common.auth import Caller
from galaxy_common.db import Executor

from project_management.events import COMPONENT

__all__ = [
    "AUDIT_TABLE",
    "actor_for",
    "system_actor",
    "write",
    "write_site_release_state_change",
]

#: This component's audit table (the DDL replicates the shared shape —
#: ADR-0021; the writer validates the identifier, design › Configuration).
AUDIT_TABLE = "project_audit_record"

#: The component's audit writer — table + CHECK vocabularies are code
#: constants (a misconfiguration cannot point it elsewhere or accept an
#: out-of-vocabulary entry).
_writer = AuditWriter(
    AUDIT_TABLE,
    entity_types=PROJECT_MANAGEMENT_ENTITY_TYPES,
    actions=PROJECT_MANAGEMENT_ACTIONS,
)


def system_actor() -> tuple[str, ActorType]:
    """The component/``system`` actor for the event-driven consumer projection
    path (no JWT). Never anonymous (design D8)."""
    return resolve_actor(None, component=COMPONENT)


def actor_for(caller: Caller | None) -> tuple[str, ActorType]:
    """The actor of one HTTP command path — resolved from the **verified**
    caller (``user`` → ``(sub, human)``, ``client`` → ``(client_id,
    system)``). The delivered PM fail-closed rule applies: a missing principal
    is never ``"anonymous"`` (design D8, threat-model T-5)."""
    return resolve_actor(caller, component=COMPONENT)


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
    transaction (threat-model I-4). ``order_id`` is always None for PM (PM
    entities are not order-keyed; the milestone order refs live in
    ``context``, m-1555 item 4)."""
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


def write_site_release_state_change(
    conn: Executor,
    *,
    site_id: str,
    previous_state: str,
    new_state: str,
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> None:
    """One ``projectSite`` ``stateChange`` entry for a site's release lifecycle
    transition (add-project-hierarchy-model, task 2.2; threat-model R1): the
    old and new release state plus the correlation id, written on ``conn`` —
    the same DSQL transaction as the release commit, so a refused release
    writes no entry and a duplicate command replays without re-auditing.

    The entity type is the delivered ``projectSite`` (the released audit
    vocabulary has no ``release`` entity type — board m-4130); the release id
    is not carried in the entry."""
    write(
        conn,
        entity_type="projectSite",
        entity_id=site_id,
        action="stateChange",
        actor=actor,
        correlation_id=correlation_id,
        old_values={"releaseState": previous_state},
        new_values={"releaseState": new_state},
        context={
            "field": "releaseState",
            "oldValue": previous_state,
            "newValue": new_state,
        },
    )
