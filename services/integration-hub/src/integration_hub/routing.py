"""Capability routing domain service (add-capability-registry, design §4.1).

Holds the Pydantic v2 boundary models and validation for the capability
vocabulary, adapters and effective-dated routing rules; the TMF630 resource
serialization with the §1.1 ``fields=`` allow-lists and paging/filter
validation; and the domain services over the SQL helpers in
:mod:`integration_hub.repository`.

Validation rules (design §1.1, §3.2, §12):

- capability name ``^[a-z][A-Za-z0-9]{0,63}$`` (400 naming the value);
- route conditions restrict keys to ``vendor``, ``productSpecificationId``,
  ``region`` and ``customerId`` with non-empty string values <= 256; ``{}`` is
  a default rule;
- priority is a positive integer;
- effective window is RFC 3339 with ``effectiveTo > effectiveFrom``;
- reference validation (in the mutation transaction) for a registered
  capability, a registered non-deleted system, a declared operation and an
  adapter belonging to the same capability (400 ``UnknownReference`` naming the
  value); duplicate capability name / route priority is 409 ``StateConflict``.

Route create/patch writes the head, the immutable version row and the actor /
``changed_fields`` audit in one OCC-guarded transaction; a no-op patch writes
no version. Resolution is side-effect-free: validated query, 404 unregistered
capability, instant defaulting to now UTC, ``instant``/``resolvedAt`` aliases
and the automated target ids/version/``completionMode`` or the per-capability
manual fallback.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from galaxy_common import Executor, TmfApiError, TmfErrorKind, db
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from integration_hub import deps, repository, resolution
from integration_hub.config import API_BASE_PATH

__all__ = [
    "CAPABILITY_ADAPTER_FIELDS",
    "CAPABILITY_FIELDS",
    "CAPABILITY_NAME_PATTERN",
    "CAPABILITY_ROUTE_FIELDS",
    "CAPABILITY_ROUTE_VERSION_FIELDS",
    "CONDITION_KEYS",
    "LIMIT_DEFAULT",
    "LIMIT_MAX",
    "PATCH_ALLOW_LIST",
    "CapabilityAdapterCreate",
    "CapabilityCreate",
    "CapabilityResolutionQuery",
    "CapabilityRouteConditions",
    "CapabilityRouteCreate",
    "CapabilityRoutePatch",
    "apply_fields",
    "create_adapter",
    "create_capability",
    "create_route",
    "get_adapter",
    "get_capability",
    "get_route",
    "list_adapters",
    "list_capabilities",
    "list_route_versions",
    "list_routes",
    "parse_capability_filter",
    "parse_paging",
    "patch_route",
    "resolve_capability",
    "to_adapter_resource",
    "to_capability_resource",
    "to_route_resource",
    "to_route_version_resource",
    "validate_fields",
    "validate_resolution_query",
]

# --------------------------------------------------------------------------
# Constants (design §1.1, §4.1)
# --------------------------------------------------------------------------

CAPABILITY_NAME_PATTERN = r"^[a-z][A-Za-z0-9]{0,63}$"
_CAPABILITY_NAME_RE = re.compile(CAPABILITY_NAME_PATTERN)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
ADAPTER_OPERATION_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$"
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)
_INSTANT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:[Zz]|[+-]\d{2}:\d{2})?$"
)

#: The four allowed routing-condition / resolution-context keys.
CONDITION_KEYS: tuple[str, ...] = (
    "vendor",
    "productSpecificationId",
    "region",
    "customerId",
)
CONDITION_VALUE_MAX = 256
DESCRIPTION_MAX = 2000
SYSTEM_ID_MAX = 64
LIMIT_DEFAULT = 50
LIMIT_MAX = 1000

_IDENTITY_FIELDS: tuple[str, ...] = ("id", "href", "@type")
_ROUTE_VERSION_IDENTITY: tuple[str, ...] = ("routeId", "version")

#: §1.1 ``fields=`` allow-lists.
CAPABILITY_FIELDS: frozenset[str] = frozenset(
    {"id", "href", "@type", "name", "description", "createdAt", "updatedAt"}
)
CAPABILITY_ADAPTER_FIELDS: frozenset[str] = frozenset(
    {"id", "href", "@type", "capability", "systemId", "operation", "createdAt"}
)
CAPABILITY_ROUTE_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "href",
        "@type",
        "capability",
        "conditions",
        "priority",
        "adapterId",
        "effectiveFrom",
        "effectiveTo",
        "version",
        "createdAt",
        "updatedAt",
    }
)
CAPABILITY_ROUTE_VERSION_FIELDS: frozenset[str] = frozenset(
    {
        "routeId",
        "version",
        "action",
        "actor",
        "changedFields",
        "createdAt",
        "snapshot",
    }
)

#: The closed route merge-patch allow-list (``capability`` is immutable).
PATCH_ALLOW_LIST: frozenset[str] = frozenset(
    {"conditions", "priority", "adapterId", "effectiveFrom", "effectiveTo"}
)
_RESOLUTION_QUERY_KEYS: frozenset[str] = frozenset(
    {"capability", "instant", *CONDITION_KEYS}
)


# --------------------------------------------------------------------------
# Error helpers
# --------------------------------------------------------------------------


def _invalid(field: str, message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"{field}: {message}",
    )


def _unknown_reference(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="UnknownReference",
        message=message,
    )


def _parse_model[ModelT: BaseModel](
    model: type[ModelT], payload: Any, *, root: str = "body"
) -> ModelT:
    """Validate a Pydantic boundary model, mapping failures to ``400``."""
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ())) or root
        message = str(first.get("msg", "invalid value"))
        raw_input = first.get("input")
        if isinstance(raw_input, (str, int, float, bool)):
            message = f"{message} (got {raw_input!r})"
        raise _invalid(loc, message) from exc


# --------------------------------------------------------------------------
# Date-time helpers
# --------------------------------------------------------------------------


def _parse_iso_datetime(value: str) -> datetime:
    normalized = value.replace("t", "T").replace("z", "Z")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized)


def _parse_rfc3339(value: Any) -> datetime:
    """Parse a required-offset RFC 3339 date-time into a UTC datetime."""
    if not isinstance(value, str) or _RFC3339_RE.fullmatch(value) is None:
        raise ValueError(f"must be an RFC 3339 date-time (got {value!r})")
    try:
        parsed = _parse_iso_datetime(value)
    except ValueError as exc:
        raise ValueError(f"must be an RFC 3339 date-time (got {value!r})") from exc
    return parsed.astimezone(UTC)


def _parse_instant(value: Any) -> datetime:
    """Parse a resolution instant (an optional offset is normalized to UTC)."""
    if not isinstance(value, str) or _INSTANT_RE.fullmatch(value) is None:
        raise ValueError(f"must be an RFC 3339 date-time (got {value!r})")
    try:
        parsed = _parse_iso_datetime(value)
    except ValueError as exc:
        raise ValueError(f"must be an RFC 3339 date-time (got {value!r})") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _utc_z(value: Any) -> str | None:
    """Render a datetime/ISO string as the RFC 3339 UTC ``Z`` form."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        try:
            parsed = _parse_iso_datetime(value)
        except ValueError:
            return value
        moment = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
        return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(value)


# --------------------------------------------------------------------------
# Pydantic v2 boundary models (contract › Capability*, §1.1)
# --------------------------------------------------------------------------


class CapabilityCreate(BaseModel):
    """Contract › CapabilityCreate (closed)."""

    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(pattern=CAPABILITY_NAME_PATTERN)
    description: StrictStr | None = Field(default=None, max_length=DESCRIPTION_MAX)

    @field_validator("description", mode="before")
    @classmethod
    def _reject_null_description(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("null is not allowed")
        return value


class CapabilityAdapterCreate(BaseModel):
    """Contract › CapabilityAdapterCreate (closed)."""

    model_config = ConfigDict(extra="forbid")

    capability: StrictStr = Field(pattern=CAPABILITY_NAME_PATTERN)
    systemId: StrictStr = Field(min_length=1, max_length=SYSTEM_ID_MAX)
    operation: StrictStr = Field(pattern=ADAPTER_OPERATION_PATTERN)


class _ContextAttributes(BaseModel):
    """The four context keys used by both conditions and the resolution query.

    Every key is optional; when provided the value must be a non-empty string
    of at most 256 characters (``{}`` is valid).
    """

    model_config = ConfigDict(extra="forbid")

    vendor: StrictStr | None = None
    productSpecificationId: StrictStr | None = None
    region: StrictStr | None = None
    customerId: StrictStr | None = None

    @field_validator(*CONDITION_KEYS, mode="before")
    @classmethod
    def _check_context_value(cls, value: Any, info: ValidationInfo) -> str:
        if not isinstance(value, str) or not value or len(value) > CONDITION_VALUE_MAX:
            raise ValueError(
                f"must be a non-empty string <= {CONDITION_VALUE_MAX} "
                f"characters (got {value!r})"
            )
        return value

    def to_context(self) -> dict[str, str]:
        """The provided context attributes (absent keys omitted)."""
        out: dict[str, str] = {}
        if "vendor" in self.model_fields_set and self.vendor is not None:
            out["vendor"] = self.vendor
        if (
            "productSpecificationId" in self.model_fields_set
            and self.productSpecificationId is not None
        ):
            out["productSpecificationId"] = self.productSpecificationId
        if "region" in self.model_fields_set and self.region is not None:
            out["region"] = self.region
        if "customerId" in self.model_fields_set and self.customerId is not None:
            out["customerId"] = self.customerId
        return out


class CapabilityRouteConditions(_ContextAttributes):
    """Contract › CapabilityRouteConditions (closed; ``{}`` is a default rule)."""


class CapabilityRouteCreate(BaseModel):
    """Contract › CapabilityRouteCreate (closed)."""

    model_config = ConfigDict(extra="forbid")

    capability: StrictStr = Field(pattern=CAPABILITY_NAME_PATTERN)
    conditions: CapabilityRouteConditions = Field(
        default_factory=CapabilityRouteConditions
    )
    priority: StrictInt = Field(ge=1)
    adapterId: StrictStr = Field(min_length=1)
    effectiveFrom: datetime
    effectiveTo: datetime | None = None

    @field_validator("effectiveFrom", mode="before")
    @classmethod
    def _check_effective_from(cls, value: Any) -> datetime:
        return _parse_rfc3339(value)

    @field_validator("effectiveTo", mode="before")
    @classmethod
    def _check_effective_to(cls, value: Any) -> datetime | None:
        if value is None:
            return None
        return _parse_rfc3339(value)


class CapabilityRoutePatch(BaseModel):
    """Contract › CapabilityRoutePatch (closed; the raw allow-list and null
    rejection run in :func:`patch_route` before this parse)."""

    model_config = ConfigDict(extra="forbid")

    conditions: CapabilityRouteConditions | None = None
    priority: StrictInt | None = Field(default=None, ge=1)
    adapterId: StrictStr | None = Field(default=None, min_length=1)
    effectiveFrom: datetime | None = None
    effectiveTo: datetime | None = None

    @field_validator("effectiveFrom", "effectiveTo", mode="before")
    @classmethod
    def _check_patch_time(cls, value: Any) -> datetime:
        if value is None:
            raise ValueError("must be an RFC 3339 date-time (null is rejected)")
        return _parse_rfc3339(value)


class CapabilityResolutionQuery(_ContextAttributes):
    """The validated resolution query (capability + optional context/instant)."""

    model_config = ConfigDict(extra="forbid")

    capability: StrictStr = Field(pattern=CAPABILITY_NAME_PATTERN)
    instant: datetime | None = None

    @field_validator("instant", mode="before")
    @classmethod
    def _check_instant(cls, value: Any) -> datetime:
        return _parse_instant(value)


# --------------------------------------------------------------------------
# Query / paging / fields validation (design §1.1, §4.1)
# --------------------------------------------------------------------------


def _int_query(
    query: Mapping[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise _invalid(name, f"must be an integer (got {raw!r})") from None
    if value < minimum:
        raise _invalid(name, f"must be >= {minimum} (got {value})")
    if maximum is not None and value > maximum:
        raise _invalid(name, f"must be <= {maximum} (got {value})")
    return value


def parse_paging(query: Mapping[str, str]) -> tuple[int, int]:
    """Validate ``offset`` (>= 0, default 0) and ``limit`` (1..1000, default
    50) from a raw query mapping (§1.1 paging bounds)."""
    return (
        _int_query(query, "offset", default=0, minimum=0),
        _int_query(query, "limit", default=LIMIT_DEFAULT, minimum=1, maximum=LIMIT_MAX),
    )


def _validate_paging(offset: int, limit: int) -> None:
    if offset < 0:
        raise _invalid("offset", f"must be >= 0 (got {offset})")
    if limit < 1 or limit > LIMIT_MAX:
        raise _invalid("limit", f"must be between 1 and {LIMIT_MAX} (got {limit})")


def _validate_capability_filter(value: str | None) -> str | None:
    if value is None:
        return None
    if _CAPABILITY_NAME_RE.fullmatch(value) is None:
        raise _invalid(
            "capability",
            f"must match {CAPABILITY_NAME_PATTERN} (got {value!r})",
        )
    return value


def parse_capability_filter(query: Mapping[str, str]) -> str | None:
    """Validate the collection ``capability`` filter (name pattern; a valid
    but unregistered name is accepted and yields an empty page)."""
    raw = query.get("capability")
    if raw is None:
        return None
    return _validate_capability_filter(raw)


def _field_tokens(fields: str | None, allowed: frozenset[str]) -> list[str]:
    if not fields:
        return []
    tokens: list[str] = []
    for raw in fields.split(","):
        token = raw.strip()
        if not token:
            continue
        if "." in token:
            raise _invalid("fields", f"nested attribute '{token}' is not allowed")
        if token not in allowed:
            raise _invalid("fields", f"unknown attribute '{token}'")
        tokens.append(token)
    return tokens


def validate_fields(fields: str | None, allowed: frozenset[str]) -> None:
    """Validate a ``fields=`` allow-list selection before any query (§4.1)."""
    _field_tokens(fields, allowed)


def apply_fields(
    resource: dict[str, Any],
    fields: str | None,
    *,
    allowed: frozenset[str],
    identity: tuple[str, ...] = _IDENTITY_FIELDS,
) -> dict[str, Any]:
    """Top-level ``fields=`` selection (TMF630): unknown/nested attributes are
    400 naming the attribute; identity fields are always kept."""
    tokens = _field_tokens(fields, allowed)
    if not tokens:
        return resource
    wanted = set(tokens)
    selected = {key: value for key, value in resource.items() if key in wanted}
    for key in identity:
        if key in resource:
            selected[key] = resource[key]
    return selected


# --------------------------------------------------------------------------
# TMF630 resource serialization
# --------------------------------------------------------------------------


def to_capability_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Contract › Capability."""
    resource: dict[str, Any] = {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/capability/{row['id']}",
        "@type": "Capability",
        "name": row["name"],
        "createdAt": _utc_z(row["created_at"]),
        "updatedAt": _utc_z(row["updated_at"]),
    }
    if row.get("description") is not None:
        resource["description"] = row["description"]
    return resource


def to_adapter_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Contract › CapabilityAdapter."""
    return {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/capabilityAdapter/{row['id']}",
        "@type": "CapabilityAdapter",
        "capability": row["capability_name"],
        "systemId": row["system_id"],
        "operation": row["operation"],
        "createdAt": _utc_z(row["created_at"]),
    }


def to_route_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Contract › CapabilityRoute (``effectiveTo`` always present, null when
    open-ended)."""
    return {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/capabilityRoute/{row['id']}",
        "@type": "CapabilityRoute",
        "capability": row["capability_name"],
        "conditions": row["conditions"],
        "priority": row["priority"],
        "adapterId": row["adapter_id"],
        "effectiveFrom": _utc_z(row["effective_from"]),
        "effectiveTo": _utc_z(row["effective_to"]),
        "version": row["current_version"],
        "createdAt": _utc_z(row["created_at"]),
        "updatedAt": _utc_z(row["updated_at"]),
    }


def to_route_version_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Contract › CapabilityRouteVersion (the immutable audit record)."""
    return {
        "routeId": row["route_id"],
        "version": row["version"],
        "action": row["action"],
        "actor": row["actor"],
        "changedFields": row["changed_fields"],
        "createdAt": _utc_z(row["created_at"]),
        "snapshot": row["snapshot"],
    }


# --------------------------------------------------------------------------
# Request-id / reference helpers
# --------------------------------------------------------------------------


def _canonical_uuid(value: str) -> str | None:
    if _UUID_RE.fullmatch(value) is None:
        return None
    return value.lower()


def _require_uuid(value: str, *, what: str) -> str:
    """Unknown or malformed path ids are a TMF-shaped 404 (§1.1)."""
    canonical = _canonical_uuid(value)
    if canonical is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no {what} with id '{value}'",
        )
    return canonical


def _is_unique_violation(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "23505"


def _check_capability_exists(conn: Executor, capability_name: str) -> None:
    if repository.load_capability_by_name(conn, capability_name) is None:
        raise _unknown_reference(f"capability: '{capability_name}' is not registered")


def _check_adapter_references(
    conn: Executor,
    *,
    capability_name: str,
    system_id: str,
    operation: str,
) -> None:
    """Adapter save-time reference validation (inside the mutation Tx)."""
    _check_capability_exists(conn, capability_name)
    system = repository.load_system(conn, system_id)
    if system is None:
        raise _unknown_reference(f"systemId: '{system_id}' is not a registered system")
    operations = system.get("operations") or []
    declared = any(
        isinstance(op, dict) and op.get("name") == operation for op in operations
    )
    if not declared:
        raise _unknown_reference(
            f"operation: '{operation}' is not declared by system '{system_id}'"
        )


def _resolve_adapter_reference(
    conn: Executor, *, capability_name: str, adapter_id: str
) -> str:
    """Validate a routing rule's adapter reference; returns the canonical
    (lower-case) adapter id to store. 400 ``UnknownReference`` naming the
    value when the adapter is unknown, malformed, or belongs to another
    capability (§12)."""
    _check_capability_exists(conn, capability_name)
    canonical = _canonical_uuid(adapter_id)
    if canonical is None:
        raise _unknown_reference(
            f"adapterId: '{adapter_id}' is not a registered capability adapter"
        )
    adapter = repository.load_adapter(conn, canonical)
    if adapter is None:
        raise _unknown_reference(
            f"adapterId: '{adapter_id}' is not a registered capability adapter"
        )
    if adapter["capability_name"] != capability_name:
        raise _unknown_reference(
            f"adapterId: '{adapter_id}' belongs to capability "
            f"'{adapter['capability_name']}', not '{capability_name}'"
        )
    return canonical


def _priority_conflict(
    capability_name: str, priority: int, *, exclude_route_id: str | None = None
) -> TmfApiError:
    """409 naming the conflicting routing rule id (§3.2)."""

    def work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_routes(
            conn, capability_name=capability_name, offset=0, limit=LIMIT_MAX
        )

    try:
        rows = db.transaction(work, provider=deps.get_provider())
    except Exception:  # noqa: BLE001 - conflict lookup is best effort
        rows = []
    conflict = next(
        (
            row
            for row in rows
            if int(row["priority"]) == priority and row["id"] != exclude_route_id
        ),
        None,
    )
    if conflict is not None:
        message = (
            f"priority {priority} for capability '{capability_name}' is already "
            f"used by routing rule '{conflict['id']}'"
        )
    else:
        message = (
            f"priority {priority} for capability '{capability_name}' is already in use"
        )
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StateConflict", message=message
    )


# --------------------------------------------------------------------------
# Capability services
# --------------------------------------------------------------------------


def create_capability(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Create a capability definition (unique name; duplicate → 409 naming the
    name)."""
    entry = _parse_model(CapabilityCreate, payload)
    capability_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any] | None:
        repository.insert_capability(
            conn,
            capability_id=capability_id,
            name=entry.name,
            description=entry.description,
            actor=actor,
        )
        return repository.load_capability(conn, capability_id)

    try:
        created = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:
        if _is_unique_violation(exc):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=f"a capability named '{entry.name}' already exists",
            ) from exc
        raise
    if created is None:  # pragma: no cover - the insert just committed
        raise RuntimeError("capability row vanished after insert")
    return to_capability_resource(created)


def get_capability(capability_id: str, *, fields: str | None = None) -> dict[str, Any]:
    validate_fields(fields, CAPABILITY_FIELDS)
    key = _require_uuid(capability_id, what="capability")

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_capability(conn, key)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no capability with id '{capability_id}'",
        )
    return apply_fields(to_capability_resource(row), fields, allowed=CAPABILITY_FIELDS)


def list_capabilities(
    *,
    offset: int = 0,
    limit: int = LIMIT_DEFAULT,
    fields: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    _validate_paging(offset, limit)
    validate_fields(fields, CAPABILITY_FIELDS)

    def work(conn: Executor) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_capabilities(conn, offset=offset, limit=limit)
        total = repository.count_capabilities(conn)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return (
        [
            apply_fields(to_capability_resource(row), fields, allowed=CAPABILITY_FIELDS)
            for row in rows
        ],
        total,
    )


# --------------------------------------------------------------------------
# Capability adapter services
# --------------------------------------------------------------------------


def create_adapter(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Create a capability adapter after validating the capability, the live
    (non-deleted) system and its declared operation in the same transaction."""
    entry = _parse_model(CapabilityAdapterCreate, payload)
    adapter_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any] | None:
        _check_adapter_references(
            conn,
            capability_name=entry.capability,
            system_id=entry.systemId,
            operation=entry.operation,
        )
        repository.insert_adapter(
            conn,
            adapter_id=adapter_id,
            capability_name=entry.capability,
            system_id=entry.systemId,
            operation=entry.operation,
            actor=actor,
        )
        return repository.load_adapter(conn, adapter_id)

    created = db.transaction(work, provider=deps.get_provider())
    if created is None:  # pragma: no cover - the insert just committed
        raise RuntimeError("capability adapter row vanished after insert")
    return to_adapter_resource(created)


def get_adapter(adapter_id: str, *, fields: str | None = None) -> dict[str, Any]:
    validate_fields(fields, CAPABILITY_ADAPTER_FIELDS)
    key = _require_uuid(adapter_id, what="capability adapter")

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_adapter(conn, key)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no capability adapter with id '{adapter_id}'",
        )
    return apply_fields(
        to_adapter_resource(row), fields, allowed=CAPABILITY_ADAPTER_FIELDS
    )


def list_adapters(
    *,
    capability: str | None = None,
    offset: int = 0,
    limit: int = LIMIT_DEFAULT,
    fields: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    _validate_paging(offset, limit)
    capability_filter = _validate_capability_filter(capability)
    validate_fields(fields, CAPABILITY_ADAPTER_FIELDS)

    def work(conn: Executor) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_adapters(
            conn,
            capability_name=capability_filter,
            offset=offset,
            limit=limit,
        )
        total = repository.count_adapters(conn, capability_name=capability_filter)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return (
        [
            apply_fields(
                to_adapter_resource(row),
                fields,
                allowed=CAPABILITY_ADAPTER_FIELDS,
            )
            for row in rows
        ],
        total,
    )


# --------------------------------------------------------------------------
# Routing rule services
# --------------------------------------------------------------------------


def _parse_route_create(payload: Mapping[str, Any]) -> CapabilityRouteCreate:
    entry = _parse_model(CapabilityRouteCreate, payload)
    if entry.effectiveTo is not None and entry.effectiveTo <= entry.effectiveFrom:
        raise _invalid("effectiveTo", "must be after effectiveFrom")
    return entry


def create_route(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Create a routing rule: validates syntax/references, then writes the
    head (v1) and immutable version row in one OCC transaction."""
    entry = _parse_route_create(payload)
    conditions = entry.conditions.to_context()
    route_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any] | None:
        adapter_key = _resolve_adapter_reference(
            conn, capability_name=entry.capability, adapter_id=entry.adapterId
        )
        repository.insert_route_with_version(
            conn,
            route_id=route_id,
            capability_name=entry.capability,
            adapter_id=adapter_key,
            priority=entry.priority,
            effective_from=entry.effectiveFrom,
            effective_to=entry.effectiveTo,
            conditions=conditions,
            actor=actor,
        )
        return repository.load_route(conn, route_id)

    try:
        created = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:
        if _is_unique_violation(exc):
            raise _priority_conflict(
                entry.capability, entry.priority, exclude_route_id=None
            ) from exc
        raise
    if created is None:  # pragma: no cover - the insert just committed
        raise RuntimeError("capability route row vanished after insert")
    return to_route_resource(created)


def get_route(route_id: str, *, fields: str | None = None) -> dict[str, Any]:
    validate_fields(fields, CAPABILITY_ROUTE_FIELDS)
    key = _require_uuid(route_id, what="capability route")

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_route(conn, key)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no capability route with id '{route_id}'",
        )
    return apply_fields(to_route_resource(row), fields, allowed=CAPABILITY_ROUTE_FIELDS)


def _validate_patch_body(patch: Mapping[str, Any]) -> None:
    """Closed allow-list + null rejection outside the transaction (§3.2)."""
    for key, value in patch.items():
        if key == "capability":
            raise _invalid(
                "capability",
                "is immutable; a routing rule cannot change capability",
            )
        if key not in PATCH_ALLOW_LIST:
            raise _invalid(key, "is not a mutable field (closed allow-list)")
        if value is None:
            raise _invalid(key, "null is rejected (merge-patch)")


def patch_route(
    route_id: str, patch: Mapping[str, Any], *, actor: str
) -> dict[str, Any]:
    """Merge-patch a routing rule: re-validate the merged rule, then update
    the head + append the immutable version row in one OCC transaction. A
    patch that changes no field returns the current rule unchanged (no new
    version/audit). ``capability`` is immutable (400 naming it)."""
    _validate_patch_body(patch)
    parsed_patch = _parse_model(CapabilityRoutePatch, dict(patch), root="body")
    route_key = _require_uuid(route_id, what="capability route")
    conflict_context: dict[str, Any] = {}

    def work(conn: Executor) -> dict[str, Any] | None:
        current = repository.load_route(conn, route_key)
        if current is None:
            return None
        current_conditions = (
            dict(current["conditions"])
            if isinstance(current["conditions"], dict)
            else {}
        )
        merged_conditions = dict(current_conditions)
        if (
            "conditions" in parsed_patch.model_fields_set
            and parsed_patch.conditions is not None
        ):
            merged_conditions.update(parsed_patch.conditions.to_context())
        merged_priority = (
            parsed_patch.priority
            if "priority" in parsed_patch.model_fields_set
            and parsed_patch.priority is not None
            else int(current["priority"])
        )
        merged_adapter_id = (
            parsed_patch.adapterId
            if "adapterId" in parsed_patch.model_fields_set
            and parsed_patch.adapterId is not None
            else str(current["adapter_id"])
        )
        merged_from = (
            _utc_z(parsed_patch.effectiveFrom)
            if "effectiveFrom" in parsed_patch.model_fields_set
            and parsed_patch.effectiveFrom is not None
            else _utc_z(current["effective_from"])
        )
        merged_to = (
            _utc_z(parsed_patch.effectiveTo)
            if "effectiveTo" in parsed_patch.model_fields_set
            and parsed_patch.effectiveTo is not None
            else _utc_z(current["effective_to"])
        )
        merged_payload = {
            "capability": str(current["capability_name"]),
            "conditions": merged_conditions,
            "priority": merged_priority,
            "adapterId": merged_adapter_id,
            "effectiveFrom": merged_from,
            "effectiveTo": merged_to,
        }
        merged_entry = _parse_route_create(merged_payload)
        changed_fields: list[str] = []
        if merged_entry.conditions.to_context() != current_conditions:
            changed_fields.append("conditions")
        if merged_entry.priority != int(current["priority"]):
            changed_fields.append("priority")
        current_adapter = (
            _canonical_uuid(str(current["adapter_id"]))
            or str(current["adapter_id"]).lower()
        )
        merged_adapter = (
            _canonical_uuid(merged_entry.adapterId) or merged_entry.adapterId.lower()
        )
        if merged_adapter != current_adapter:
            changed_fields.append("adapterId")
        if _utc_z(merged_entry.effectiveFrom) != _utc_z(current["effective_from"]):
            changed_fields.append("effectiveFrom")
        current_to = current["effective_to"]
        if (merged_entry.effectiveTo is None) != (current_to is None) or (
            merged_entry.effectiveTo is not None
            and _utc_z(merged_entry.effectiveTo) != _utc_z(current_to)
        ):
            changed_fields.append("effectiveTo")
        ordered_changes = sorted(changed_fields)
        if not ordered_changes:
            return current
        canonical_adapter = _resolve_adapter_reference(
            conn,
            capability_name=merged_entry.capability,
            adapter_id=merged_entry.adapterId,
        )
        conflict_context["capability"] = merged_entry.capability
        conflict_context["priority"] = merged_entry.priority
        updated = repository.update_route_with_version(
            conn,
            route_id=route_key,
            capability_name=merged_entry.capability,
            adapter_id=canonical_adapter,
            priority=merged_entry.priority,
            effective_from=merged_entry.effectiveFrom,
            effective_to=merged_entry.effectiveTo,
            conditions=merged_entry.conditions.to_context(),
            actor=actor,
            changed_fields=ordered_changes,
            new_version=int(current["current_version"]) + 1,
        )
        if not updated:
            return None
        return repository.load_route(conn, route_key)

    try:
        result = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:
        if _is_unique_violation(exc):
            raise _priority_conflict(
                str(conflict_context.get("capability", "")),
                int(conflict_context.get("priority", 0)),
                exclude_route_id=route_key,
            ) from exc
        raise
    if result is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no capability route with id '{route_id}'",
        )
    return to_route_resource(result)


def list_routes(
    *,
    capability: str | None = None,
    offset: int = 0,
    limit: int = LIMIT_DEFAULT,
    fields: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    _validate_paging(offset, limit)
    capability_filter = _validate_capability_filter(capability)
    validate_fields(fields, CAPABILITY_ROUTE_FIELDS)

    def work(conn: Executor) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_routes(
            conn,
            capability_name=capability_filter,
            offset=offset,
            limit=limit,
        )
        total = repository.count_routes(conn, capability_name=capability_filter)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return (
        [
            apply_fields(
                to_route_resource(row), fields, allowed=CAPABILITY_ROUTE_FIELDS
            )
            for row in rows
        ],
        total,
    )


def list_route_versions(
    *,
    route_id: str,
    offset: int = 0,
    limit: int = LIMIT_DEFAULT,
    fields: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    _validate_paging(offset, limit)
    validate_fields(fields, CAPABILITY_ROUTE_VERSION_FIELDS)
    key = _require_uuid(route_id, what="capability route")

    def work(
        conn: Executor,
    ) -> tuple[bool, list[dict[str, Any]], int]:
        if repository.load_route(conn, key) is None:
            return False, [], 0
        rows = repository.list_route_versions(
            conn, route_id=key, offset=offset, limit=limit
        )
        total = repository.count_route_versions(conn, route_id=key)
        return True, rows, total

    exists, rows, total = db.transaction(work, provider=deps.get_provider())
    if not exists:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no capability route with id '{route_id}'",
        )
    return (
        [
            apply_fields(
                to_route_version_resource(row),
                fields,
                allowed=CAPABILITY_ROUTE_VERSION_FIELDS,
                identity=_ROUTE_VERSION_IDENTITY,
            )
            for row in rows
        ],
        total,
    )


# --------------------------------------------------------------------------
# Resolution query (side-effect-free)
# --------------------------------------------------------------------------


def validate_resolution_query(query: Mapping[str, str]) -> CapabilityResolutionQuery:
    """Validate the resolution query keys, capability, context values and
    instant (400 naming the offending field/value; §1.1, §4.1)."""
    for key in query:
        if key not in _RESOLUTION_QUERY_KEYS:
            raise _invalid(key, "is not an allowed resolution query attribute")
    if query.get("capability") is None:
        raise _invalid("capability", "is required")
    payload = {
        key: value for key, value in query.items() if key in _RESOLUTION_QUERY_KEYS
    }
    return _parse_model(CapabilityResolutionQuery, payload, root="query")


def resolve_capability(query: Mapping[str, str]) -> dict[str, Any]:
    """Resolve a capability at an instant (default now UTC).

    Side-effect-free: validates the query, 404s an unregistered capability,
    reads the effective routes in one transaction, runs the pure matcher and
    returns the winning automated target (with ``routingRuleVersion`` and the
    bound operation's ``completionMode`` when loadable) or the per-capability
    manual fallback with no ids.
    """
    parsed = validate_resolution_query(query)
    instant = parsed.instant if parsed.instant is not None else datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    instant = instant.astimezone(UTC)
    context = parsed.to_context()

    def work(
        conn: Executor,
    ) -> tuple[Mapping[str, Any], dict[str, Any], str | None] | None:
        if repository.load_capability_by_name(conn, parsed.capability) is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                reason="NotFound",
                message=f"capability '{parsed.capability}' is not registered",
            )
        rules = repository.select_effective_routes(
            conn, capability_name=parsed.capability, instant=instant
        )
        rule = resolution.select_route(rules, context)
        if rule is None:
            return None
        adapter = repository.load_adapter(conn, str(rule["adapter_id"]))
        if adapter is None:
            return None
        system = repository.load_system_any(conn, str(adapter["system_id"]))
        completion_mode: str | None = None
        if system is not None:
            operations = system.get("operations") or []
            if isinstance(operations, list):
                for operation in operations:
                    if (
                        isinstance(operation, dict)
                        and operation.get("name") == adapter["operation"]
                    ):
                        candidate = operation.get("completion")
                        if candidate in ("sync", "callback", "poll"):
                            completion_mode = str(candidate)
                        break
        return rule, adapter, completion_mode

    resolved = db.transaction(work, provider=deps.get_provider())
    iso = _utc_z(instant)
    if resolved is None:
        return {
            "capability": parsed.capability,
            "instant": iso,
            "resolvedAt": iso,
            "adapterKind": "manual",
        }
    rule, adapter, completion_mode = resolved
    resource: dict[str, Any] = {
        "capability": parsed.capability,
        "instant": iso,
        "resolvedAt": iso,
        "adapterKind": "automated",
        "adapterId": str(adapter["id"]),
        "routingRuleId": str(rule["id"]),
        "routingRuleVersion": int(rule["current_version"]),
        "systemId": str(adapter["system_id"]),
        "operation": str(adapter["operation"]),
    }
    if completion_mode is not None:
        resource["completionMode"] = completion_mode
    return resource
