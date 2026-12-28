"""The service-catalog audit-trail writer (add-catalog-effective-dates-and-
promotion task 5.1, design D8).

One module-level :class:`~galaxy_common.audit.AuditWriter` against this
component's ``service_catalog_audit_record`` table, plus the actor helpers the
write hooks use. The shared writer is **reused, not re-implemented** (design
D8): it runs redact → ``assert_no_secrets`` → parameterized INSERT on the
caller's connection (the same DSQL transaction as the state change), so the
audit row commits atomically with the change or not at all.

The catalog audit shape carries an ``environment`` column and **no** ``order_id``
(catalogs have no orders) — the shared writer's catalog variant (constructed
with an ``environments`` vocabulary) produces exactly that shape. The service
catalog also audits decomposition rules, so its entity-type vocabulary gains
``decompositionRule`` (``SERVICE_CATALOG_ENTITY_TYPES``).

Every hook is one :func:`write` call inside an existing OCC-guarded transaction.
Rejected/failed operations write **nothing** — the write happens only on the
committing path, so this is structural (design D8).

``deps``/``web``/``events`` are imported lazily inside the functions that need
them: the service modules import this module at module load, and those three
import the services back (``deps`` → ``specs``/``rules``), so a top-level import
here would be a circular import.
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.audit import (
    CATALOG_ACTIONS,
    CATALOG_ENVIRONMENTS,
    SERVICE_CATALOG_ENTITY_TYPES,
    ActorType,
    AuditEntry,
    AuditWriter,
    resolve_actor,
)
from galaxy_common.auth import Caller, current_caller
from galaxy_common.observability import get_correlation

from service_catalog import repository
from service_catalog.common import invalid_input
from service_catalog.config import auth_config

__all__ = [
    "AUDIT_TABLE",
    "actor_for",
    "current_actor",
    "current_correlation_id",
    "get_handler",
    "list_handler",
    "system_actor",
    "write",
]

#: This component's audit table (the DDL replicates the shared shape +
#: ``environment``; the writer validates the identifier, design › Configuration).
AUDIT_TABLE = "service_catalog_audit_record"

#: The component's audit writer — table + CHECK vocabularies are code constants
#: (a misconfiguration cannot point it elsewhere or accept an out-of-vocabulary
#: entry). The ``environments`` vocabulary selects the catalog column shape
#: (environment, no order_id).
_writer = AuditWriter(
    AUDIT_TABLE,
    entity_types=SERVICE_CATALOG_ENTITY_TYPES,
    actions=CATALOG_ACTIONS,
    environments=CATALOG_ENVIRONMENTS,
)


def _component() -> str:
    # Lazy: events imports deps, which imports the services that import this
    # module (circular at load time; resolved at call time).
    from service_catalog.events import COMPONENT

    return COMPONENT


def system_actor() -> tuple[str, ActorType]:
    """The component/``system`` actor for an internal step (no JWT; the expiry
    sweep). Never anonymous (design D8)."""
    return resolve_actor(None, component=_component())


def actor_for(caller: Caller | None) -> tuple[str, ActorType]:
    """The actor of one HTTP command path — resolved from the **verified**
    caller (``user`` → ``(sub, human)``, ``client`` → ``(client_id, system)``);
    ``None`` (an internal step) falls back to the component/``system``. Never a
    caller-writable header (threat-model T-5)."""
    return resolve_actor(caller, component=_component())


def current_actor() -> tuple[str, ActorType]:
    """The actor of the current request (the verified caller, else the
    component/``system``). Resolved at the call site so a service method can
    attribute the change without threading the caller through its signature."""
    return actor_for(current_caller())


def current_correlation_id() -> str:
    """The request's correlation id (``""`` outside a request context, e.g. an
    internal step or a unit test)."""
    ctx = get_correlation()
    return ctx.correlation_id if ctx else ""


def write(
    conn: Any,
    *,
    entity_type: str,
    entity_id: str,
    action: str,
    actor: tuple[str, ActorType],
    correlation_id: str,
    environment: str,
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
        environment=environment,
        old_values=old_values or {},
        new_values=new_values or {},
        context=context or {},
    )
    _writer.write(conn, entry)


# --------------------------------------------------------------------------
# Audit-record read routes (task 5.2 — auth-only reads; write methods are
# refused by the router with a 405, so no DML path exists)
# --------------------------------------------------------------------------

#: The ``fields=`` allow-list: every attribute of the ``AuditRecord`` schema.
#: An unknown attribute is rejected with a 400.
_AUDIT_ALLOWED_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "entityType",
        "entityId",
        "action",
        "actorId",
        "actorType",
        "environment",
        "correlationId",
        "oldValues",
        "newValues",
        "context",
        "recordedAt",
    }
)

#: The audit entity-type vocabulary (matches the DDL CHECK + the writer).
#: ``archetype`` and ``modifier`` are the add-archetype-registry additions.
_AUDIT_ENTITY_TYPES = (
    "serviceSpecification",
    "decompositionRule",
    "promotionRequest",
    "archetype",
    "modifier",
)

#: The audit environment vocabulary (matches the DDL CHECK).
_AUDIT_ENVIRONMENTS = ("dev", "test", "prod")


def _uuid_or_404(value: str | None) -> uuid.UUID:
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


def list_audit_records_handler(request: TmfRequest) -> TmfResponse:
    """``GET /auditRecord`` — paginated, filterable collection (auth-only read;
    no Cedar decision). Newest first by ``recordedAt``."""
    from service_catalog import deps, web

    offset, limit = web.parse_paging(request)
    # Contract validation: the enum filters reject an invalid/empty value.
    entity_type = request.query.get("entityType")
    if "entityType" in request.query and entity_type not in _AUDIT_ENTITY_TYPES:
        raise invalid_input(
            f"entityType filter must be one of {', '.join(_AUDIT_ENTITY_TYPES)}"
        )
    action = request.query.get("action")
    if "action" in request.query and action not in CATALOG_ACTIONS:
        raise invalid_input("action filter is outside the audit vocabulary")
    environment = request.query.get("environment")
    if "environment" in request.query and environment not in _AUDIT_ENVIRONMENTS:
        raise invalid_input("environment filter must be one of dev, test, prod")
    entity_id = request.query.get("entityId")
    if "entityId" in request.query and not entity_id:
        raise invalid_input("entityId filter must be a non-empty string")
    actor_id = request.query.get("actorId")
    if "actorId" in request.query and not actor_id:
        raise invalid_input("actorId filter must be a non-empty string")
    fields = web.parse_fields(request, _AUDIT_ALLOWED_FIELDS)
    total, records = db.transaction(
        lambda conn: repository.list_audit_records(
            conn,
            entity_id=entity_id,
            entity_type=entity_type,
            action=action,
            actor_id=actor_id,
            environment=environment,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = web.project(
        [web.with_identity(r, "auditRecord", "AuditRecord") for r in records],
        fields,
        frozenset(),
    )
    return TmfResponse(200, items, headers=web.page_headers(total, len(items)))


def get_audit_record_handler(request: TmfRequest) -> TmfResponse:
    """``GET /auditRecord/{id}`` — one record (auth-only read). An unknown (or
    non-UUID) id is a 404."""
    from service_catalog import deps, web

    fields = web.parse_fields(request, _AUDIT_ALLOWED_FIELDS)
    record_id = str(_uuid_or_404(web.path_id(request, "auditRecord")))
    record = db.transaction(
        lambda conn: repository.load_audit_record(conn, record_id),
        provider=deps.get_provider(),
    )
    if record is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    body = web.with_identity(record, "auditRecord", "AuditRecord")
    return TmfResponse(200, web.project([body], fields, frozenset())[0])


list_handler = tmf_handler(
    list_audit_records_handler,
    handler_name="auditRecord.list",
    auth=auth_config(),
)

get_handler = tmf_handler(
    get_audit_record_handler,
    handler_name="auditRecord.item",
    auth=auth_config(),
)
