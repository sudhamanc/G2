"""The product-catalog audit-trail writer (add-catalog-effective-dates-and-
promotion task 5.1, design D8).

One module-level :class:`~galaxy_common.audit.AuditWriter` against this
component's ``product_catalog_audit_record`` table, plus the actor helpers the
write hooks use. The shared writer is **reused, not re-implemented** (design
D8): it runs redact → ``assert_no_secrets`` → parameterized INSERT on the
caller's connection (the same DSQL transaction as the state change), so the
audit row commits atomically with the change or not at all.

The catalog audit shape carries an ``environment`` column and **no** ``order_id``
(catalogs have no orders) — the shared writer's catalog variant (constructed
with an ``environments`` vocabulary) produces exactly that shape.

Every hook is one :func:`write` call inside an existing OCC-guarded transaction.
Rejected/failed operations write **nothing** — the write happens only on the
committing path, so this is structural (design D8).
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
    PRODUCT_CATALOG_ENTITY_TYPES,
    ActorType,
    AuditEntry,
    AuditWriter,
    resolve_actor,
)
from galaxy_common.auth import Caller
from galaxy_common.db import Executor

from product_catalog import deps, repository
from product_catalog.config import API_BASE_PATH, auth_config
from product_catalog.events import COMPONENT

__all__ = [
    "AUDIT_TABLE",
    "actor_for",
    "get_handler",
    "list_handler",
    "system_actor",
    "write",
]

#: This component's audit table (the DDL replicates the shared shape +
#: ``environment``; the writer validates the identifier, design › Configuration).
AUDIT_TABLE = "product_catalog_audit_record"

#: The component's audit writer — table + CHECK vocabularies are code constants
#: (a misconfiguration cannot point it elsewhere or accept an out-of-vocabulary
#: entry). The ``environments`` vocabulary selects the catalog column shape
#: (environment, no order_id).
_writer = AuditWriter(
    AUDIT_TABLE,
    entity_types=PRODUCT_CATALOG_ENTITY_TYPES,
    actions=CATALOG_ACTIONS,
    environments=CATALOG_ENVIRONMENTS,
)


def system_actor() -> tuple[str, ActorType]:
    """The component/``system`` actor for an internal step (no JWT; the expiry
    sweep). Never anonymous (design D8)."""
    return resolve_actor(None, component=COMPONENT)


def actor_for(caller: Caller | None) -> tuple[str, ActorType]:
    """The actor of one HTTP command path — resolved from the **verified**
    caller (``user`` → ``(sub, human)``, ``client`` → ``(client_id, system)``);
    ``None`` (an internal step) falls back to the component/``system``. Never a
    caller-writable header (threat-model T-5)."""
    return resolve_actor(caller, component=COMPONENT)


def write(
    conn: Executor,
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

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")

#: The ``fields=`` allow-list: every attribute of the ``AuditRecord`` schema
#: (contract › AuditRecordFields). An unknown attribute is rejected with a 400.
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
_AUDIT_ENTITY_TYPES = ("productSpecification", "promotionRequest")

#: The audit environment vocabulary (matches the DDL CHECK).
_AUDIT_ENVIRONMENTS = ("dev", "test", "prod")


def _audit_resource(record: dict[str, Any]) -> dict[str, Any]:
    """Map an audit-record row dict to the TMF ``AuditRecord`` body (adds
    ``href``/``@type``)."""
    body = dict(record)
    body["href"] = f"{API_BASE_PATH}/auditRecord/{record['id']}"
    body["@type"] = "AuditRecord"
    return body


def _parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract
    (offset minimum 0; limit minimum 1, maximum 1000). A schema-violating value
    is rejected with a TMF 400 — no silent clamping."""
    offset_raw = request.query.get("offset")
    if offset_raw is None:
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    limit_raw = request.query.get("limit")
    if limit_raw is None:
        limit = 50
    else:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    if offset < 0:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    if limit < 1 or limit > 1000:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return offset, limit


def _parse_fields(request: TmfRequest) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list (a post-query
    projection — it never reaches the SQL text)."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - _AUDIT_ALLOWED_FIELDS)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def _apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def _apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    return _apply_fields([item], fields)[0]


def _page_headers(total: int, returned: int) -> dict[str, str]:
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def _path_id(request: TmfRequest) -> str | None:
    """The ``{id}`` path segment following ``auditRecord``."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == "auditRecord" and index + 1 < len(segments):
            return segments[index + 1]
    return None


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
    offset, limit = _parse_paging(request)
    # Contract validation: the enum filters reject an invalid/empty value.
    entity_type = request.query.get("entityType")
    if "entityType" in request.query and entity_type not in _AUDIT_ENTITY_TYPES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="entityType filter must be one of productSpecification, "
            "promotionRequest",
        )
    action = request.query.get("action")
    if "action" in request.query and action not in CATALOG_ACTIONS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="action filter is outside the audit vocabulary",
        )
    environment = request.query.get("environment")
    if "environment" in request.query and environment not in _AUDIT_ENVIRONMENTS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="environment filter must be one of dev, test, prod",
        )
    entity_id = request.query.get("entityId")
    if "entityId" in request.query and not entity_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="entityId filter must be a non-empty string",
        )
    actor_id = request.query.get("actorId")
    if "actorId" in request.query and not actor_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="actorId filter must be a non-empty string",
        )
    fields = _parse_fields(request)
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
    items = _apply_fields([_audit_resource(r) for r in records], fields)
    return TmfResponse(200, items, headers=_page_headers(total, len(items)))


def get_audit_record_handler(request: TmfRequest) -> TmfResponse:
    """``GET /auditRecord/{id}`` — one record (auth-only read). An unknown (or
    non-UUID) id is a 404."""
    fields = _parse_fields(request)
    record_id = str(_uuid_or_404(_path_id(request)))
    record = db.transaction(
        lambda conn: repository.load_audit_record(conn, record_id),
        provider=deps.get_provider(),
    )
    if record is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _apply_fields_one(_audit_resource(record), fields))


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
