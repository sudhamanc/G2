"""Shared TMF630 request/response helpers (the identity-access
``tmf_helpers`` precedent — one module so the resource handlers stay thin).

Paging (``offset``/``limit`` + ``X-Total-Count``/``X-Result-Count``), the
``fields=`` allow-list (post-query projection — it never reaches the SQL
text), filter parsing (present-but-empty is a 400 — Schemathesis ST201), the
required ``Idempotency-Key`` enforcement (D4: the natural-key unique
constraint is the functional no-duplicate guarantee; the header is required
on every state-changing command and its absence is a 400
``MissingIdempotencyKey``), the pydantic validation-error mapping (400
naming the field) and the resource mappers (row → TMF resource).
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common import TmfRequest
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.tmf import TmfApiError
from pydantic import BaseModel, ValidationError

from model_registry import domain
from model_registry.config import BASE_PATH

__all__ = [
    "actor_of",
    "apply_fields",
    "apply_fields_one",
    "audit_entry_to_resource",
    "binding_to_resource",
    "closed_model",
    "current_correlation_id",
    "page_headers",
    "parse_enum_filter",
    "parse_fields",
    "parse_filter",
    "parse_paging",
    "path_segment",
    "profile_to_resource",
    "require_idempotency_key",
    "uuid_or_404",
    "validation_error",
]

_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000

_IDEMPOTENCY_KEY_HEADER = "idempotency-key"

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")


def path_segment(request: TmfRequest, resource_name: str) -> str | None:
    """The segment following ``resource_name`` in the path (None if absent)."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == resource_name and index + 1 < len(segments):
            return segments[index + 1]
    return None


def uuid_or_404(value: str | None) -> uuid.UUID:
    """A path id as a UUID, or a TMF 404 (a malformed id addresses nothing)."""
    if value is None:
        raise domain.not_found("resource", "")
    try:
        return uuid.UUID(value)
    except ValueError:
        raise domain.not_found("resource", value) from None


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract
    (``minimum: 0`` / ``minimum: 1, maximum: 1000``). A schema-violating
    value is **rejected** with a TMF 400 — there is no silent clamping."""
    offset_raw = request.query.get("offset")
    if offset_raw is None:
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise domain.invalid_input("offset must be an integer") from None
    limit_raw = request.query.get("limit")
    if limit_raw is None:
        limit = 50
    else:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise domain.invalid_input("limit must be an integer") from None
    if offset < _PAGING_OFFSET_MIN:
        raise domain.invalid_input("offset must not be negative")
    if limit < _PAGING_LIMIT_MIN or limit > _PAGING_LIMIT_MAX:
        raise domain.invalid_input("limit must be between 1 and 1000")
    return offset, limit


def page_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging response headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def parse_fields(request: TmfRequest, allowed: frozenset[str]) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list. Returns
    None when absent; an unknown attribute is a TMF 400 naming it. The
    selection is a **post-query projection** — it never reaches the SQL."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - allowed)
    if unknown:
        raise domain.invalid_input(f"Unknown fields attribute '{unknown[0]}'")
    return selected


def parse_filter(request: TmfRequest, name: str) -> str | None:
    """A query filter value (contract ``minLength: 1``): a present-but-empty
    value is a TMF 400 — a schema-violating request is never accepted."""
    value = request.query.get(name)
    if value is not None and not value:
        raise domain.invalid_input(f"Filter '{name}' must not be empty")
    return value


def parse_enum_filter(
    request: TmfRequest, name: str, allowed: tuple[str, ...]
) -> str | None:
    """A query filter validated against the contract enum: a present value
    outside the enum is a TMF 400 naming it."""
    value = parse_filter(request, name)
    if value is not None and value not in allowed:
        raise domain.invalid_input(
            f"Filter '{name}' must be one of {', '.join(allowed)}"
        )
    return value


def require_idempotency_key(request: TmfRequest) -> str:
    """The required ``Idempotency-Key`` of a state-changing command (D4):
    absent → 400 ``MissingIdempotencyKey``. The functional no-duplicate
    guarantee is the DSQL unique constraint; the key guards the command and
    traces the request."""
    key = request.headers.get(_IDEMPOTENCY_KEY_HEADER, "")
    if not key.strip():
        raise domain.missing_idempotency_key()
    return key


def apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields)[0]


def validation_error(exc: ValidationError) -> TmfApiError:
    """A pydantic validation failure as a TMF 400 **naming the field** (the
    message never carries a submitted secret value — T-1)."""
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def current_correlation_id() -> str:
    """The active correlation id (the handler factory guarantees one)."""
    correlation = get_correlation()
    return (
        correlation.correlation_id if correlation is not None else new_correlation_id()
    )


# --------------------------------------------------------------------------
# Resource mappers (row → TMF resource; contract › schemas)
# --------------------------------------------------------------------------


def profile_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The ``ModelProfile`` resource. ``fallbackProfileName`` is nullable in
    the contract (``["string", "null"]``) and is emitted as null when none
    is declared (the list example carries it)."""
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/modelProfile/{resource_id}",
        "@type": "ModelProfile",
        "name": str(row["name"]),
        "provider": str(row["provider"]),
        "baseUrl": str(row["base_url"]),
        "modelId": str(row["model_id"]),
        "authType": str(row["auth_type"]),
        "secretReference": str(row["secret_reference"]),
        "timeoutSeconds": int(row["timeout_seconds"]),
        "maxTokens": int(row["max_tokens"]),
        "fallbackProfileName": (
            str(row["fallback_profile_name"])
            if row.get("fallback_profile_name") is not None
            else None
        ),
        "state": str(row["state"]),
        "createdAt": domain.iso(row.get("created_at")),
        "updatedAt": domain.iso(row.get("updated_at")),
    }


def binding_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The ``AgentModelBinding`` resource."""
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/agentModelBinding/{resource_id}",
        "@type": "AgentModelBinding",
        "agent": str(row["agent"]),
        "profileName": str(row["profile_name"]),
        "createdAt": domain.iso(row.get("created_at")),
        "updatedAt": domain.iso(row.get("updated_at")),
    }


def audit_entry_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The ``RegistryAuditEntry`` resource. ``changedFields`` carries the
    old/new values as recorded — a ``secretReference`` change records the
    old/new **reference identifiers**, never a value (T-6). The property is
    **omitted** when the entry records no field changes (contract ›
    RegistryAuditEntry: ``changedFields`` is optional and ``type: array`` —
    a NULL column is never emitted as null, test-1/ST108)."""
    resource_id = str(row["id"])
    resource: dict[str, Any] = {
        "id": resource_id,
        "href": f"{BASE_PATH}/registryAuditEntry/{resource_id}",
        "@type": "RegistryAuditEntry",
        "actor": str(row["actor"]),
        "actorKind": str(row["actor_kind"]),
        "action": str(row["action"]),
        "targetType": str(row["target_type"]),
        "targetId": str(row["target_id"]),
        "targetName": row.get("target_name"),
        "correlationId": str(row["correlation_id"]),
        "createdAt": domain.iso(row.get("created_at")),
    }
    changed = row.get("changed_fields")
    if isinstance(changed, list):
        resource["changedFields"] = changed
    return resource


def actor_of() -> tuple[str, str]:
    """The acting principal (user ``sub`` or M2M ``client_id``) and kind for
    the audit row and the event body (T-6/T-11)."""
    from galaxy_common.auth import current_caller

    caller = current_caller()
    if caller is None:
        # Defensive: every handler runs behind tmf_handler(auth=...).
        return "unknown", "user"
    return caller.subject, caller.kind


def closed_model[ModelT: BaseModel](
    model: type[ModelT], payload: dict[str, Any] | None
) -> ModelT:
    """Validate a closed (``extra='forbid'``) command payload; a validation
    failure is a TMF 400 naming the field."""
    if payload is None:
        raise domain.invalid_input("a request body is required")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise validation_error(exc) from exc
