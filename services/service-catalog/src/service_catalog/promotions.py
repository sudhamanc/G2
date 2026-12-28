"""Promotion requests for service-catalog (add-catalog-effective-dates-and-
promotion, design › Workflows B/C, › Handlers).

A ``promotionRequest`` is a TMF630-style extension resource: an approval-gated
request to move an **active** service specification version **or** an active
decomposition rule version into the **next** environment (``dev → test``,
``test → prod``). The request row is its own state machine —
``pendingApproval → promoted | rejected | cancelled | rolledBack`` (all
terminal); there is no coordinator.

The ``sourceType`` discriminator (``specification`` | ``decompositionRule``)
selects the source loader and the apply shape:

- **specification** — the source spec version + its characteristic rows are
  copied into the target environment as ``active``; the
  ``fulfillment_pattern_id`` pointer is copied verbatim (pattern content is
  global; pattern promotion deferred — HLD Risks). The effective-date guards
  (``validFrom`` gate, ``validTo`` expiry) apply.
- **decompositionRule** — the rule row (``condition``/``condition_version``
  verbatim) + its target rows are copied into the target environment as
  ``active``, then the rule head is upserted for the target environment
  (delivered G1 technique). Rules carry **no effective dates**, so the
  ``validFrom``/``validTo`` guards are spec-only (documented in the contract);
  the TM-02 ``active`` re-check still applies.

The three unit-of-work shapes (design › Workflows) run inside the delivered OCC
retry wrapper as plain synchronous DSQL transactions:

- **create / cancel** (task 7.1) — one transaction: eligibility guards, the
  ``pendingApproval`` insert, the family-guard upsert (write-skew serializer),
  the audit row and the ``PromotionStateChangeEvent`` outbox row.
- **approve / reject** (task 7.2) — approval re-checks the source (still
  ``active`` — TM-02; ``validFrom`` passed and ``validTo`` not passed — TM-04,
  spec sources only) and, on approve, applies the promotion **atomically in one
  transaction**. Any failure aborts everything.
- **rollback** (task 7.3) — one transaction: most-recent-only, once per
  promotion, reason required; the state-guarded conditional swaps are
  0-rows-pinned (TM-03) — a 0-row match is a 409 ``StateConflict`` with nothing
  changed.

Every same-family write transaction upserts the
``service_catalog_promotion_family_guard`` row (the delivered rule_head
guard-row technique, D9), so concurrent violators collide (40001) and the whole
transaction retries and re-validates → a clean 409, never a second pending
request, a double apply or an out-of-order rollback.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor, count_from, select_from
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from service_catalog import audit, deps, events, repository
from service_catalog.config import API_BASE_PATH, auth_config

__all__ = [
    "PROMOTION_STATES",
    "SOURCE_TYPES",
    "TARGET_ENVIRONMENTS",
    "approve_handler",
    "cancel_handler",
    "create_handler",
    "find_most_recent_promoted",
    "find_pending_for_family",
    "insert_promotion_request",
    "item_handler",
    "list_handler",
    "list_promotion_requests",
    "load_promotion_request",
    "mark_cancelled",
    "mark_promoted",
    "mark_rejected",
    "mark_rolled_back",
    "next_environment",
    "promotion_resource",
    "reject_handler",
    "rollback_handler",
    "upsert_family_guard",
]

#: The promotion state machine (terminal states are terminal).
PROMOTION_STATES: frozenset[str] = frozenset(
    {"pendingApproval", "promoted", "rejected", "cancelled", "rolledBack"}
)

#: The source-type discriminator (contract › PromotionRequest.sourceType).
SOURCE_TYPES: frozenset[str] = frozenset({"specification", "decompositionRule"})

#: The target environments (only next-environment moves are allowed).
TARGET_ENVIRONMENTS: tuple[str, ...] = ("test", "prod")

#: The next-environment map (design › Promotion state machine eligibility).
_NEXT_ENVIRONMENT: dict[str, str] = {"dev": "test", "test": "prod"}


def next_environment(environment: str) -> str | None:
    """The only allowed target from ``environment`` (None if not a source env)."""
    return _NEXT_ENVIRONMENT.get(environment)


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters — AGENTS.md §8.4)
# --------------------------------------------------------------------------

_PROMOTION_COLUMNS: tuple[str, ...] = (
    "id",
    "source_type",
    "family_key",
    "source_version_id",
    "target_environment",
    "state",
    "requester_id",
    "approver_id",
    "reason",
    "rejection_reason",
    "rollback_point_version_id",
    "applied_version_id",
    "row_version",
    "created_at",
    "updated_at",
    "decided_at",
    "rolled_back_at",
)

_SELECT_PROMOTION_BY_ID = select_from(
    _PROMOTION_COLUMNS, "service_catalog_promotion_request", where=("id = %s",)
)

_SELECT_PENDING_FOR_FAMILY = (
    "SELECT id FROM service_catalog_promotion_request "
    "WHERE family_key = %s AND state = 'pendingApproval' "
    "ORDER BY created_at LIMIT %s"
)

_SELECT_MOST_RECENT_PROMOTED = (
    "SELECT id FROM service_catalog_promotion_request "
    "WHERE family_key = %s AND target_environment = %s AND state = 'promoted' "
    "ORDER BY decided_at DESC LIMIT %s"
)

_UPSERT_FAMILY_GUARD = (
    "INSERT INTO service_catalog_promotion_family_guard (family_key, row_version) "
    "VALUES (%s, 1) "
    "ON CONFLICT (family_key) DO UPDATE SET "
    "row_version = service_catalog_promotion_family_guard.row_version + 1"
)

_INSERT_PROMOTION = (
    "INSERT INTO service_catalog_promotion_request "
    "(id, source_type, family_key, source_version_id, target_environment, state, "
    "requester_id, reason) "
    "VALUES (%s, %s, %s, %s, %s, 'pendingApproval', %s, %s)"
)

# State-transition updates (fixed literals; one per terminal move so the SQL
# shape is deterministic and each sets exactly its own columns).
_UPDATE_REJECTED = (
    "UPDATE service_catalog_promotion_request SET state = 'rejected', "
    "approver_id = %s, rejection_reason = %s, decided_at = now(), "
    "updated_at = now() WHERE id = %s AND state = 'pendingApproval'"
)
_UPDATE_CANCELLED = (
    "UPDATE service_catalog_promotion_request SET state = 'cancelled', "
    "updated_at = now() WHERE id = %s AND state = 'pendingApproval'"
)
_UPDATE_PROMOTED = (
    "UPDATE service_catalog_promotion_request SET state = 'promoted', "
    "approver_id = %s, applied_version_id = %s, rollback_point_version_id = %s, "
    "decided_at = now(), updated_at = now() "
    "WHERE id = %s AND state = 'pendingApproval'"
)
_UPDATE_ROLLED_BACK = (
    "UPDATE service_catalog_promotion_request SET state = 'rolledBack', "
    "rolled_back_at = now(), updated_at = now() "
    "WHERE id = %s AND state = 'promoted'"
)

#: Collection filters (fixed condition literals joined with AND; values are
#: parameters). ``fields=`` is a post-query projection, never in the SQL text.
_LIST_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "targetEnvironment": "target_environment = %s",
    "sourceType": "source_type = %s",
    "familyKey": "family_key = %s",
}
_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "targetEnvironment",
    "sourceType",
    "familyKey",
)


def _rowcount(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    if isinstance(rowcount, int) and rowcount >= 0:
        return rowcount
    return 0


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def promotion_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map a promotion-request row dict to its resource attributes (the handler
    adds ``href``/``@type``).

    Unset (``None``) attributes are **omitted**, never emitted as ``null``: the
    contract (``PromotionRequest``) declares every optional attribute as a
    non-nullable ``type: string`` — an absent field satisfies the schema — and
    the repo-wide TMF convention is ``exclude_none`` (TEST-CAT-1, board m-2406).
    The required identity attributes (``id``, ``sourceType``, ``familyKey``,
    ``sourceVersionId``, ``targetEnvironment``, ``state``, ``requesterId``) are
    never ``None`` on a stored row, so they are always present.
    """
    raw: dict[str, Any] = {
        "id": str(row["id"]),
        "sourceType": row["source_type"],
        "familyKey": row["family_key"],
        "sourceVersionId": str(row["source_version_id"]),
        "targetEnvironment": row["target_environment"],
        "state": row["state"],
        "requesterId": row["requester_id"],
        "approverId": row.get("approver_id"),
        "reason": row.get("reason"),
        "rejectionReason": row.get("rejection_reason"),
        "rollbackPointVersionId": (
            str(row["rollback_point_version_id"])
            if row.get("rollback_point_version_id") is not None
            else None
        ),
        "appliedVersionId": (
            str(row["applied_version_id"])
            if row.get("applied_version_id") is not None
            else None
        ),
        "createdAt": _iso(row.get("created_at")),
        "updatedAt": _iso(row.get("updated_at")),
        "decidedAt": _iso(row.get("decided_at")),
        "rolledBackAt": _iso(row.get("rolled_back_at")),
    }
    return {key: value for key, value in raw.items() if value is not None}


def _row_to_promotion(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "source_type": str(row[1]),
        "family_key": str(row[2]),
        "source_version_id": str(row[3]),
        "target_environment": str(row[4]),
        "state": str(row[5]),
        "requester_id": str(row[6]),
        "approver_id": row[7],
        "reason": row[8],
        "rejection_reason": row[9],
        "rollback_point_version_id": row[10],
        "applied_version_id": row[11],
        # ``row_version``/``created_at``/``updated_at`` carry DDL defaults in
        # production; the in-memory fake does not apply them, so a missing
        # value reads as 0/None rather than raising.
        "row_version": int(row[12]) if row[12] is not None else 0,
        "created_at": row[13],
        "updated_at": row[14],
        "decided_at": row[15],
        "rolled_back_at": row[16],
    }


def load_promotion_request(conn: Executor, request_id: str) -> dict[str, Any] | None:
    """Load one promotion request row, or None."""
    rows = _rows_of(conn.execute(_SELECT_PROMOTION_BY_ID, (request_id,)))
    return _row_to_promotion(rows[0]) if rows else None


def find_pending_for_family(conn: Executor, family_key: str) -> str | None:
    """The id of the family's open ``pendingApproval`` request, or None."""
    rows = _rows_of(conn.execute(_SELECT_PENDING_FOR_FAMILY, (family_key, 1)))
    return str(rows[0][0]) if rows else None


def find_most_recent_promoted(
    conn: Executor, family_key: str, target_environment: str
) -> str | None:
    """The id of the family's most recent ``promoted`` request in the target
    environment (the rollback eligibility check), or None."""
    rows = _rows_of(
        conn.execute(_SELECT_MOST_RECENT_PROMOTED, (family_key, target_environment, 1))
    )
    return str(rows[0][0]) if rows else None


def upsert_family_guard(conn: Executor, family_key: str) -> None:
    """Upsert the family-guard row (the write-skew serializer). Every
    same-family write transaction calls this first, so concurrent violators
    collide (40001) and the whole transaction retries and re-validates."""
    conn.execute(_UPSERT_FAMILY_GUARD, (family_key,))


def insert_promotion_request(
    conn: Executor,
    *,
    request_id: str,
    source_type: str,
    family_key: str,
    source_version_id: str,
    target_environment: str,
    requester_id: str,
    reason: str | None,
) -> None:
    """Insert a ``pendingApproval`` promotion request (caller validated the
    eligibility guards and upserted the family guard in this transaction)."""
    conn.execute(
        _INSERT_PROMOTION,
        (
            request_id,
            source_type,
            family_key,
            source_version_id,
            target_environment,
            requester_id,
            reason,
        ),
    )


def mark_rejected(
    conn: Executor, request_id: str, approver_id: str, rejection_reason: str
) -> int:
    """State-guarded ``pendingApproval → rejected``; returns rows changed
    (0 = not pending — the caller maps it to a 409 ``NotPendingApproval``)."""
    return _rowcount(
        conn.execute(_UPDATE_REJECTED, (approver_id, rejection_reason, request_id))
    )


def mark_cancelled(conn: Executor, request_id: str) -> int:
    """State-guarded ``pendingApproval → cancelled``; returns rows changed
    (0 = not pending — the caller maps it to a 409 ``NotPendingApproval``)."""
    return _rowcount(conn.execute(_UPDATE_CANCELLED, (request_id,)))


def mark_promoted(
    conn: Executor,
    request_id: str,
    approver_id: str,
    applied_version_id: str,
    rollback_point_version_id: str | None,
) -> int:
    """State-guarded ``pendingApproval → promoted``; returns rows changed
    (0 = not pending — the caller maps it to a 409 ``NotPendingApproval``)."""
    return _rowcount(
        conn.execute(
            _UPDATE_PROMOTED,
            (approver_id, applied_version_id, rollback_point_version_id, request_id),
        )
    )


def mark_rolled_back(conn: Executor, request_id: str) -> int:
    """State-guarded ``promoted → rolledBack``; returns rows changed
    (0 = not promoted — the caller maps it to a 409)."""
    return _rowcount(conn.execute(_UPDATE_ROLLED_BACK, (request_id,)))


def list_promotion_requests(
    conn: Executor,
    *,
    state: str | None,
    target_environment: str | None,
    source_type: str | None,
    family_key: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of promotion requests (newest first) plus the total count.

    The ``state``/``targetEnvironment``/``sourceType``/``familyKey`` filters use
    fixed condition literals (values are parameters); ``fields=`` is **not**
    applied here — it is a post-query projection in the handler.
    """
    values: dict[str, Any] = {}
    if state:
        values["state"] = state
    if target_environment:
        values["targetEnvironment"] = target_environment
    if source_type:
        values["sourceType"] = source_type
    if family_key:
        values["familyKey"] = family_key
    fragments = [
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )

    count_rows = _rows_of(
        conn.execute(
            count_from("service_catalog_promotion_request", where=fragments), params
        )
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _PROMOTION_COLUMNS,
                "service_catalog_promotion_request",
                where=fragments,
                order_by=("created_at DESC",),
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_row_to_promotion(row) for row in rows]


# --------------------------------------------------------------------------
# Pydantic boundary models (design §3.5 — closed payloads, TM-03)
# --------------------------------------------------------------------------


class PromotionRequestCreate(BaseModel):
    """The closed create payload (contract › PromotionRequestCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside ``{sourceType, sourceVersionId, targetEnvironment, reason}``
    — including ``state``, ``requesterId``, ``approverId``, ``id``, ``href``,
    ``createdAt`` — is rejected with a TMF 400 naming the key. The request
    always starts ``pendingApproval``; the requester is recorded from the
    caller's token.
    """

    model_config = ConfigDict(extra="forbid")

    sourceType: Literal["specification", "decompositionRule"]
    sourceVersionId: str = Field(min_length=1)
    targetEnvironment: Literal["test", "prod"]
    reason: str | None = Field(default=None, max_length=1000)


class PromotionRejection(BaseModel):
    """The closed reject payload (contract › PromotionRejection): a non-empty
    ``reason`` is required (missing/empty → 400 ``InvalidInput``)."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class PromotionRollbackRequest(BaseModel):
    """The closed rollback payload (contract › PromotionRollbackRequest): a
    non-empty ``reason`` is required."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


def _validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender."""
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            return TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{loc[0]}' is not allowed",
            )
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


def _require_body(request: TmfRequest) -> dict[str, Any]:
    """The JSON object body, or a 400 when absent."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    return request.json


# --------------------------------------------------------------------------
# Authorization (design › Security and IAM — fail-closed Cedar)
# --------------------------------------------------------------------------

_AUTHORING_ACTION = "manageServiceCatalog"
_AUTHORING_RESOURCE = "ServiceCatalogResource"
_APPROVE_ACTION = "approveCatalogPromotion"
_ROLLBACK_ACTION = "rollbackCatalogPromotion"
_PROMOTION_RESOURCE = "PromotionRequest"


def _authorize_authoring(resource_id: str | None = None) -> None:
    """Promotion create/cancel: the existing authoring action with the pinned
    ``"dev"`` constant (the request row is dev-side configuration; the dev-only
    forbid never fires — ADR-0026 §2). ``require_environment`` makes an omitted
    key fail loudly with a 503 (TM-01 defense-in-depth)."""
    authorize(
        action=_AUTHORING_ACTION,
        resource=_AUTHORING_RESOURCE,
        resource_id=resource_id,
        extra_context={"environment": "dev"},
        require_environment=True,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_approve(resource_id: str) -> None:
    """Approve/reject: the admin-only action (no permit policy exists — the
    delivered ``adminFullAccess`` blanket covers it; every other role is a 403).
    **No environment context** (the forbid targets authoring actions only)."""
    authorize(
        action=_APPROVE_ACTION,
        resource=_PROMOTION_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_rollback(resource_id: str) -> None:
    """Rollback: the author-role + admin action (no environment context)."""
    authorize(
        action=_ROLLBACK_ACTION,
        resource=_PROMOTION_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


# --------------------------------------------------------------------------
# Resource mapping + fields= selection
# --------------------------------------------------------------------------

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")

#: The ``fields=`` allow-list: every attribute of the ``PromotionRequest``
#: schema (contract › PromotionRequestFields). An unknown attribute is a 400.
_PROMOTION_ALLOWED_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "sourceType",
        "familyKey",
        "sourceVersionId",
        "targetEnvironment",
        "state",
        "requesterId",
        "approverId",
        "reason",
        "rejectionReason",
        "rollbackPointVersionId",
        "appliedVersionId",
        "createdAt",
        "updatedAt",
        "decidedAt",
        "rolledBackAt",
    }
)


def promotion_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map a promotion-request row dict to the TMF ``PromotionRequest`` body
    (adds ``href``/``@type``)."""
    body = promotion_to_resource(row)
    body["href"] = f"{API_BASE_PATH}/promotionRequest/{row['id']}"
    body["@type"] = "PromotionRequest"
    return body


def _parse_fields(request: TmfRequest) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list (a post-query
    projection — it never reaches the SQL text)."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - _PROMOTION_ALLOWED_FIELDS)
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


def _page_headers(total: int, returned: int) -> dict[str, str]:
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def _path_id(request: TmfRequest) -> str | None:
    """The ``{id}`` path segment following ``promotionRequest``."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == "promotionRequest" and index + 1 < len(segments):
            return segments[index + 1]
    return None


def _uuid_or_404(value: str | None) -> uuid.UUID:
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


# --------------------------------------------------------------------------
# Source loading (the sourceType discriminator)
# --------------------------------------------------------------------------


def _load_source(
    conn: Executor, source_type: str, source_version_id: str
) -> dict[str, Any] | None:
    """Load the promotion source (spec version or rule version) into a common
    shape, or None when it does not exist.

    The common shape carries ``family_key`` (the spec family slug, or the rule's
    ``product_spec_id``), ``lifecycle_status``, ``environment`` and
    ``version_number``. ``valid_from``/``valid_to`` are spec-only (rules carry
    no effective dates — they read as ``None``)."""
    if source_type == "specification":
        spec = repository.load_spec_summary(conn, source_version_id)
        if spec is None:
            return None
        return {
            "source_type": "specification",
            "id": spec["id"],
            "family_key": spec["family_key"],
            "lifecycle_status": spec["lifecycle_status"],
            "environment": spec["environment"],
            "version_number": spec["version_number"],
            "name": spec["name"],
            "family_name": spec["family_name"],
            "service_role": spec["service_role"],
            "valid_from": spec.get("valid_from"),
            "valid_to": spec.get("valid_to"),
        }
    rule = repository.load_rule(conn, source_version_id)
    if rule is None:
        return None
    return {
        "source_type": "decompositionRule",
        "id": rule["id"],
        "family_key": rule["product_spec_id"],
        "lifecycle_status": rule["lifecycle_status"],
        "environment": rule["environment"],
        "version_number": rule["version_number"],
        "name": None,
        "family_name": None,
        "service_role": None,
        "valid_from": None,
        "valid_to": None,
    }


def _source_environment(conn: Executor, row: dict[str, Any]) -> str:
    """The source version's environment for a request-level audit record (the
    request is anchored to its source); ``"dev"`` when the source is gone."""
    source = _load_source(conn, row["source_type"], row["source_version_id"])
    return source["environment"] if source is not None else "dev"


# --------------------------------------------------------------------------
# Business logic — create / cancel / list / get (task 7.1)
# --------------------------------------------------------------------------


def create_promotion_request(request: TmfRequest) -> TmfResponse:
    """``POST /promotionRequest`` — raise a ``pendingApproval`` request.

    Validation order: parse the closed payload (400) → authorize the authoring
    action with the ``"dev"`` constant (403/503) → one transaction: load the
    source (404) → upsert the family guard → source ``active`` (409) →
    next-environment move (400) → one-pending-per-family (409) → insert +
    audit + outbox. Publish after commit.
    """
    body_dict = _require_body(request)
    try:
        body = PromotionRequestCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    # The create evaluation carries the pinned "dev" constant (the request row
    # is dev-side configuration; the dev-only forbid never fires).
    _authorize_authoring()

    actor = audit.actor_for(current_caller())
    requester_id = actor[0]
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        # Load the source version (404 unknown). The summary carries the
        # internal family_key the request row needs.
        source = _load_source(conn, body.sourceType, body.sourceVersionId)
        if source is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        family_key = source["family_key"]

        # Write-skew serializer (D9): every same-family write transaction
        # upserts the guard row first, so concurrent violators collide (40001)
        # and the whole transaction retries and re-validates.
        upsert_family_guard(conn, family_key)

        # Source must be active (TM-02: pins the promotion content at creation).
        if source["lifecycle_status"] != "active":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="Only an active source version can be promoted",
            )
        # Next-environment move only (dev → test, test → prod).
        expected = next_environment(source["environment"])
        if expected != body.targetEnvironment:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"Target environment must be the next environment "
                    f"({source['environment']} → {expected})"
                ),
            )
        # One pending request per family.
        pending = find_pending_for_family(conn, family_key)
        if pending is not None:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="PendingPromotionExists",
                message=f"A pending promotion request already exists for family '{family_key}'",
            )

        request_id = str(uuid.uuid4())
        insert_promotion_request(
            conn,
            request_id=request_id,
            source_type=body.sourceType,
            family_key=family_key,
            source_version_id=body.sourceVersionId,
            target_environment=body.targetEnvironment,
            requester_id=requester_id,
            reason=body.reason,
        )
        # Same-transaction audit row (design D8): a rejected create writes
        # nothing — this runs only on the committing path.
        audit.write(
            conn,
            entity_type="promotionRequest",
            entity_id=request_id,
            action="promotionCreated",
            actor=actor,
            correlation_id=correlation_id,
            environment=source["environment"],
            new_values={
                "state": "pendingApproval",
                "sourceType": body.sourceType,
                "sourceVersionId": body.sourceVersionId,
                "targetEnvironment": body.targetEnvironment,
            },
        )
        outbox_row = events.write_promotion_event(
            conn,
            request_id=request_id,
            source_type=body.sourceType,
            family_key=family_key,
            source_version_id=body.sourceVersionId,
            target_environment=body.targetEnvironment,
            state="pendingApproval",
            requester_id=requester_id,
            correlation_id=correlation_id,
        )
        row = load_promotion_request(conn, request_id)
        if row is None:  # pragma: no cover — the insert just committed
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return row, outbox_row

    row, outbox_row = db.transaction(work, provider=deps.get_provider())
    # After commit: publish (a publish failure is absorbed — the sweeper
    # recovers the row; the 201 is unaffected).
    events.publish_outbox_row(outbox_row)

    resource = promotion_resource(row)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


def cancel_promotion_request(request: TmfRequest) -> TmfResponse:
    """``POST /promotionRequest/{id}/cancel`` — cancel a pending request.

    Only the **requester** may cancel (403 ``Forbidden`` otherwise); a
    non-pending request is a 409 ``NotPendingApproval``. One transaction:
    load (404) → requester check (403) → pending check (409) → mark cancelled
    + audit + outbox.
    """
    request_id = str(_uuid_or_404(_path_id(request)))
    _authorize_authoring(resource_id=request_id)

    actor = audit.actor_for(current_caller())
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        row = load_promotion_request(conn, request_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # Only the requester may cancel (application check — the Cedar action
        # is the authoring action; the requester restriction is here).
        if row["requester_id"] != actor[0]:
            raise TmfApiError(
                TmfErrorKind.AUTHORIZATION,
                reason="Forbidden",
                message="Only the requester may cancel a promotion request",
            )
        # State-guarded pendingApproval → cancelled (0 rows = not pending).
        if mark_cancelled(conn, request_id) == 0:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotPendingApproval",
                message="Only a pendingApproval request can be cancelled",
            )
        audit.write(
            conn,
            entity_type="promotionRequest",
            entity_id=request_id,
            action="promotionCancelled",
            actor=actor,
            correlation_id=correlation_id,
            environment=_source_environment(conn, row),
            old_values={"state": "pendingApproval"},
            new_values={"state": "cancelled"},
        )
        outbox_row = events.write_promotion_event(
            conn,
            request_id=request_id,
            source_type=row["source_type"],
            family_key=row["family_key"],
            source_version_id=row["source_version_id"],
            target_environment=row["target_environment"],
            state="cancelled",
            requester_id=row["requester_id"],
            correlation_id=correlation_id,
        )
        updated = load_promotion_request(conn, request_id)
        if updated is None:  # pragma: no cover
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_outbox_row(outbox_row)
    return TmfResponse(200, promotion_resource(updated))


def list_promotion_requests_handler(request: TmfRequest) -> TmfResponse:
    """``GET /promotionRequest`` — paginated, filterable collection (auth-only
    read; no Cedar decision). Newest first by ``createdAt``."""
    offset, limit = _parse_paging(request)
    state = request.query.get("state")
    if "state" in request.query and state not in PROMOTION_STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="state filter must be one of pendingApproval, promoted, "
            "rejected, cancelled, rolledBack",
        )
    target_environment = request.query.get("targetEnvironment")
    if (
        "targetEnvironment" in request.query
        and target_environment not in TARGET_ENVIRONMENTS
    ):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetEnvironment filter must be one of test, prod",
        )
    source_type = request.query.get("sourceType")
    if "sourceType" in request.query and source_type not in SOURCE_TYPES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="sourceType filter must be one of specification, decompositionRule",
        )
    family_key = request.query.get("familyKey")
    if "familyKey" in request.query and not family_key:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="familyKey filter must be a non-empty string",
        )
    fields = _parse_fields(request)
    total, rows = db.transaction(
        lambda conn: list_promotion_requests(
            conn,
            state=state,
            target_environment=target_environment,
            source_type=source_type,
            family_key=family_key,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = _apply_fields([promotion_resource(row) for row in rows], fields)
    return TmfResponse(200, items, headers=_page_headers(total, len(items)))


def get_promotion_request(request: TmfRequest) -> TmfResponse:
    """``GET /promotionRequest/{id}`` — one request (auth-only read)."""
    fields = _parse_fields(request)
    request_id = str(_uuid_or_404(_path_id(request)))
    row = db.transaction(
        lambda conn: load_promotion_request(conn, request_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _apply_fields_one(promotion_resource(row), fields))


# --------------------------------------------------------------------------
# Business logic — approve / reject (task 7.2)
# --------------------------------------------------------------------------


def _apply_spec_promotion(
    conn: Executor,
    *,
    source: dict[str, Any],
    target_environment: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Copy the source spec version + children into the target as ``active`` and
    retire the target predecessor (design › Workflows B steps 3-6). Returns the
    applied version and the retired predecessor (or None for a first promotion).
    """
    family_key = source["family_key"]
    # Find the target predecessor (the rollback point) BEFORE the copy — once
    # the source is copied into the target as active, the applied version would
    # be the active one, not the predecessor.
    predecessor_id = repository.find_active_spec_in_environment(
        conn, family_key, target_environment
    )
    predecessor: dict[str, Any] | None = None
    if predecessor_id is not None:
        predecessor = repository.load_spec_summary(conn, predecessor_id)

    # Copy the source + children into the target as active (next version).
    applied = repository.copy_specification(conn, source["id"], target_environment)
    if applied is None:  # pragma: no cover — the source was just loaded
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # Retire the target predecessor (the rollback point), if any.
    if (
        predecessor_id is not None
        and repository.retire_spec_version(conn, predecessor_id) == 0
    ):
        # The guard did not hold — abort (nothing changed).
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="The target predecessor could not be retired",
        )
    return applied, predecessor


def _apply_rule_promotion(
    conn: Executor,
    *,
    source: dict[str, Any],
    target_environment: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Copy the source rule + targets into the target as ``active``, retire the
    target predecessor and upsert the head for the target environment (design ›
    Workflows B step 5, delivered G1 technique). Returns the applied rule and
    the retired predecessor (or None for a first promotion)."""
    product_spec_id = source["family_key"]
    # Find the target predecessor (the rollback point) BEFORE the copy.
    predecessor_id = repository.find_active_rule_in_environment(
        conn, product_spec_id, target_environment
    )
    predecessor: dict[str, Any] | None = None
    if predecessor_id is not None:
        predecessor = repository.load_rule(conn, predecessor_id)

    # Copy the source rule + targets into the target as active (next version).
    applied = repository.copy_rule(conn, source["id"], target_environment)
    if applied is None:  # pragma: no cover — the source was just loaded
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # Retire the target predecessor (the rollback point), if any.
    if (
        predecessor_id is not None
        and repository.retire_rule_version(conn, predecessor_id) == 0
    ):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="The target predecessor rule could not be retired",
        )
    # Point the target environment's head at the applied rule (G1).
    repository.set_rule_head(conn, product_spec_id, target_environment, applied["id"])
    return applied, predecessor


def approve_promotion_request(request: TmfRequest) -> TmfResponse:
    """``POST /promotionRequest/{id}/approve`` — approve and **apply the
    promotion atomically in one transaction** (design › Workflows B).

    Guards, first failure wins, nothing stored: the request must be
    ``pendingApproval`` (409 ``NotPendingApproval``); the requester may not
    approve their own request (409 ``SelfApprovalDisallowed``); the source must
    still exist (404), be a valid next-environment move from the **stored**
    source environment (400), have its ``validFrom`` passed (409
    ``NotYetEffective`` — spec sources only), still be ``active`` (409
    ``StateConflict`` — TM-02) and its ``validTo`` not passed (409
    ``SourceExpired`` — TM-04, spec sources only). On success the source +
    children are copied into the target as ``active``, the target predecessor is
    retired (recorded as the rollback point), the request reaches ``promoted``;
    audit + outbox rows commit atomically. Any failure aborts everything.
    """
    request_id = str(_uuid_or_404(_path_id(request)))
    _authorize_approve(request_id)

    actor = audit.actor_for(current_caller())
    approver_id = actor[0]
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
        row = load_promotion_request(conn, request_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # Guards, first failure wins (design › Workflows B step 1).
        if row["state"] != "pendingApproval":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotPendingApproval",
                message="Only a pendingApproval request can be approved",
            )
        if row["requester_id"] == approver_id:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="SelfApprovalDisallowed",
                message="The requester may not approve their own request",
            )
        source = _load_source(conn, row["source_type"], row["source_version_id"])
        if source is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # Re-validate the next-environment move from the STORED source
        # environment (the request could be stale).
        expected = next_environment(source["environment"])
        if expected != row["target_environment"]:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"Target environment must be the next environment "
                    f"({source['environment']} → {expected})"
                ),
            )
        # validFrom must have passed (the activation gate, database clock) —
        # spec sources only (rules carry no effective dates).
        if source["source_type"] == "specification":
            blocking = repository.check_activation_gate(conn, row["source_version_id"])
            if blocking is not None:
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="NotYetEffective",
                    message=(
                        f"Cannot approve: validFrom {_iso(blocking)} has not passed yet"
                    ),
                )
        # The source must still be active (TM-02 — pins the applied content).
        if source["lifecycle_status"] != "active":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="The source version is no longer active",
            )
        # The source's validTo must not have passed (TM-04) — spec sources only.
        if source["source_type"] == "specification":
            expired = repository.check_source_expired(conn, row["source_version_id"])
            if expired is not None:
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="SourceExpired",
                    message=(
                        f"Cannot approve: the source's validTo {_iso(expired)} "
                        f"has passed"
                    ),
                )

        family_key = source["family_key"]
        target_environment = row["target_environment"]
        # Write-skew serializer (D9).
        upsert_family_guard(conn, family_key)

        # Apply the promotion (spec or rule) atomically.
        if source["source_type"] == "specification":
            applied, predecessor = _apply_spec_promotion(
                conn, source=source, target_environment=target_environment
            )
        else:
            applied, predecessor = _apply_rule_promotion(
                conn, source=source, target_environment=target_environment
            )
        applied_id = applied["id"]
        # The rollback point is the retired predecessor (if any).
        rollback_point_id = predecessor["id"] if predecessor is not None else None

        # mark-request (state-guarded pendingApproval → promoted), recording the
        # applied version and the rollback point.
        if (
            mark_promoted(conn, request_id, approver_id, applied_id, rollback_point_id)
            == 0
        ):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotPendingApproval",
                message="Only a pendingApproval request can be approved",
            )

        # Audit rows (design › Workflows B step 8).
        audit.write(
            conn,
            entity_type="promotionRequest",
            entity_id=request_id,
            action="promotionApproved",
            actor=actor,
            correlation_id=correlation_id,
            environment=target_environment,
            new_values={
                "state": "promoted",
                "appliedVersionId": applied_id,
                "rollbackPointVersionId": rollback_point_id,
            },
        )
        applied_entity = (
            "serviceSpecification"
            if source["source_type"] == "specification"
            else "decompositionRule"
        )
        audit.write(
            conn,
            entity_type=applied_entity,
            entity_id=applied_id,
            action="promotionApplied",
            actor=actor,
            correlation_id=correlation_id,
            environment=target_environment,
            new_values={
                "version": applied["version_number"],
                "environment": target_environment,
                "lifecycleStatus": "active",
            },
        )
        if predecessor is not None:
            audit.write(
                conn,
                entity_type=applied_entity,
                entity_id=predecessor["id"],
                action="lifecycleTransition",
                actor=actor,
                correlation_id=correlation_id,
                environment=target_environment,
                old_values={"lifecycleStatus": "active"},
                new_values={"lifecycleStatus": "retired"},
            )

        # Outbox rows (design › Workflows B step 9).
        outbox_rows: list[OutboxRow] = []
        outbox_rows.append(
            events.write_promotion_event(
                conn,
                request_id=request_id,
                source_type=row["source_type"],
                family_key=family_key,
                source_version_id=row["source_version_id"],
                target_environment=target_environment,
                state="promoted",
                requester_id=row["requester_id"],
                approver_id=approver_id,
                applied_version_id=applied_id,
                rollback_point_version_id=rollback_point_id,
                correlation_id=correlation_id,
            )
        )
        if source["source_type"] == "specification":
            outbox_rows.append(
                events.write_spec_state_change_event(
                    conn, applied, correlation_id=correlation_id
                )
            )
            if predecessor is not None:
                # The predecessor dict was loaded BEFORE the retire, so its
                # ``lifecycle_status`` is stale — pass the post-retire status
                # explicitly (TEST-CAT-3, board m-2409; product-catalog does the
                # same via ``new_status="retired"``).
                outbox_rows.append(
                    events.write_spec_state_change_event(
                        conn,
                        predecessor,
                        correlation_id=correlation_id,
                        new_status="retired",
                    )
                )
        else:
            outbox_rows.append(
                events.write_rule_state_change_event(
                    conn, applied, correlation_id=correlation_id
                )
            )
            if predecessor is not None:
                outbox_rows.append(
                    events.write_rule_state_change_event(
                        conn,
                        predecessor,
                        correlation_id=correlation_id,
                        new_status="retired",
                    )
                )

        updated = load_promotion_request(conn, request_id)
        if updated is None:  # pragma: no cover
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return updated, outbox_rows

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    for outbox_row in outbox_rows:
        events.publish_outbox_row(outbox_row)
    return TmfResponse(200, promotion_resource(updated))


def reject_promotion_request(request: TmfRequest) -> TmfResponse:
    """``POST /promotionRequest/{id}/reject`` — reject a pending request.

    Same authorization as approval (platform admin only); self-rejection is a
    409 ``SelfApprovalDisallowed``; a non-pending request is a 409
    ``NotPendingApproval``. A non-empty ``reason`` is required (400 at the
    boundary). One transaction: mark rejected + audit + outbox.
    """
    request_id = str(_uuid_or_404(_path_id(request)))
    # Body validation (400) before authorize — the delivered create pattern.
    body_dict = _require_body(request)
    try:
        body = PromotionRejection.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    _authorize_approve(request_id)

    actor = audit.actor_for(current_caller())
    approver_id = actor[0]
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        row = load_promotion_request(conn, request_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if row["state"] != "pendingApproval":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotPendingApproval",
                message="Only a pendingApproval request can be rejected",
            )
        if row["requester_id"] == approver_id:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="SelfApprovalDisallowed",
                message="The requester may not reject their own request",
            )
        if mark_rejected(conn, request_id, approver_id, body.reason) == 0:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotPendingApproval",
                message="Only a pendingApproval request can be rejected",
            )
        audit.write(
            conn,
            entity_type="promotionRequest",
            entity_id=request_id,
            action="promotionRejected",
            actor=actor,
            correlation_id=correlation_id,
            environment=_source_environment(conn, row),
            old_values={"state": "pendingApproval"},
            new_values={"state": "rejected", "rejectionReason": body.reason},
        )
        outbox_row = events.write_promotion_event(
            conn,
            request_id=request_id,
            source_type=row["source_type"],
            family_key=row["family_key"],
            source_version_id=row["source_version_id"],
            target_environment=row["target_environment"],
            state="rejected",
            requester_id=row["requester_id"],
            approver_id=approver_id,
            correlation_id=correlation_id,
        )
        updated = load_promotion_request(conn, request_id)
        if updated is None:  # pragma: no cover
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_outbox_row(outbox_row)
    return TmfResponse(200, promotion_resource(updated))


# --------------------------------------------------------------------------
# Business logic — rollback (task 7.3)
# --------------------------------------------------------------------------


def rollback_promotion_request(request: TmfRequest) -> TmfResponse:
    """``POST /promotionRequest/{id}/rollback`` — roll back the most recent
    promotion of its family in **one atomic transaction** (design › Workflows C).

    Guards, first failure wins, nothing changed: the request must be
    ``promoted`` (an already-rolled-back request is a 409 ``AlreadyRolledBack``;
    any other state is a 409 ``StateConflict``); only the **most recent**
    promotion of the family in the target environment can be rolled back (an
    older one is a 409 ``NotMostRecentPromotion`` naming the newer request); a
    non-empty ``reason`` is required (400 at the boundary). The state-guarded
    conditional swaps are 0-rows-pinned (TM-03): the applied version's
    ``active → retired`` matching 0 rows (e.g. the expiry sweep already retired
    it) is a 409 ``StateConflict`` with **nothing changed**. On success the
    rollback point becomes ``active`` again (or none, for a first promotion) and
    the applied version is retired; the request reaches ``rolledBack``.
    """
    request_id = str(_uuid_or_404(_path_id(request)))
    # Body validation (400) before authorize — the delivered create pattern.
    body_dict = _require_body(request)
    try:
        body = PromotionRollbackRequest.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    _authorize_rollback(request_id)

    actor = audit.actor_for(current_caller())
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
        row = load_promotion_request(conn, request_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # State guards, first failure wins.
        if row["state"] == "rolledBack":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="AlreadyRolledBack",
                message="This promotion has already been rolled back",
            )
        if row["state"] != "promoted":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="Only a promoted request can be rolled back",
            )
        # Most-recent-only (scoped to the stored row's family + target env).
        most_recent = find_most_recent_promoted(
            conn, row["family_key"], row["target_environment"]
        )
        if most_recent != request_id:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="NotMostRecentPromotion",
                message=(
                    f"Only the most recent promotion of the family can be "
                    f"rolled back (newer request: {most_recent})"
                ),
            )

        family_key = row["family_key"]
        target_environment = row["target_environment"]
        source_type = row["source_type"]
        # Write-skew serializer (serializes against a racing newer promotion —
        # the loser retries and re-validates the most-recent check).
        upsert_family_guard(conn, family_key)

        applied_id = row["applied_version_id"]
        rollback_point_id = row["rollback_point_version_id"]
        if applied_id is None:  # pragma: no cover — a promoted row has one
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="The promotion has no applied version",
            )

        # State-guarded conditional swaps (TM-03 — 0 rows = 409, nothing
        # changed). Reactivate the rollback point (if any), then retire the
        # applied version.
        if (
            rollback_point_id is not None
            and _reactivate_source(conn, source_type, str(rollback_point_id)) == 0
        ):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="The rollback point could not be re-activated",
            )
        if _retire_source(conn, source_type, str(applied_id)) == 0:
            # The applied version is no longer active (e.g. the expiry sweep
            # already retired it) — nothing changed, fail closed.
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="The applied version is no longer active",
            )
        # For a rule promotion, point the head back at the rollback point.
        if source_type == "decompositionRule" and rollback_point_id is not None:
            repository.set_rule_head(
                conn, family_key, target_environment, str(rollback_point_id)
            )

        # mark-request (state-guarded promoted → rolledBack).
        if mark_rolled_back(conn, request_id) == 0:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="The request is no longer promoted",
            )

        # Audit rows (design › Workflows C step 7).
        audit.write(
            conn,
            entity_type="promotionRequest",
            entity_id=request_id,
            action="promotionRolledBack",
            actor=actor,
            correlation_id=correlation_id,
            environment=target_environment,
            old_values={"state": "promoted"},
            new_values={"state": "rolledBack"},
            context={"reason": body.reason},
        )
        applied_entity = (
            "serviceSpecification"
            if source_type == "specification"
            else "decompositionRule"
        )
        applied = _load_version(conn, source_type, str(applied_id))
        if applied is not None:
            audit.write(
                conn,
                entity_type=applied_entity,
                entity_id=str(applied_id),
                action="lifecycleTransition",
                actor=actor,
                correlation_id=correlation_id,
                environment=target_environment,
                old_values={"lifecycleStatus": "active"},
                new_values={"lifecycleStatus": "retired"},
            )
        rollback_point = (
            _load_version(conn, source_type, str(rollback_point_id))
            if rollback_point_id is not None
            else None
        )
        if rollback_point is not None:
            audit.write(
                conn,
                entity_type=applied_entity,
                entity_id=str(rollback_point_id),
                action="lifecycleTransition",
                actor=actor,
                correlation_id=correlation_id,
                environment=target_environment,
                old_values={"lifecycleStatus": "retired"},
                new_values={"lifecycleStatus": "active"},
            )

        # Outbox rows (design › Workflows C step 8).
        outbox_rows: list[OutboxRow] = [
            events.write_promotion_event(
                conn,
                request_id=request_id,
                source_type=source_type,
                family_key=family_key,
                source_version_id=row["source_version_id"],
                target_environment=target_environment,
                state="rolledBack",
                requester_id=row["requester_id"],
                approver_id=row["approver_id"],
                applied_version_id=str(applied_id),
                rollback_point_version_id=(
                    str(rollback_point_id) if rollback_point_id is not None else None
                ),
                correlation_id=correlation_id,
            )
        ]
        if applied is not None:
            outbox_rows.append(
                _write_version_event(conn, source_type, applied, correlation_id)
            )
        if rollback_point is not None:
            outbox_rows.append(
                _write_version_event(conn, source_type, rollback_point, correlation_id)
            )

        updated = load_promotion_request(conn, request_id)
        if updated is None:  # pragma: no cover
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return updated, outbox_rows

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    for outbox_row in outbox_rows:
        events.publish_outbox_row(outbox_row)
    return TmfResponse(200, promotion_resource(updated))


def _reactivate_source(conn: Executor, source_type: str, version_id: str) -> int:
    """State-guarded ``retired → active`` swap for the rollback point (the
    internal promotion operation — never a client PATCH)."""
    if source_type == "specification":
        return repository.reactivate_spec_version(conn, version_id)
    return repository.reactivate_rule_version(conn, version_id)


def _retire_source(conn: Executor, source_type: str, version_id: str) -> int:
    """State-guarded ``active → retired`` swap for the applied version."""
    if source_type == "specification":
        return repository.retire_spec_version(conn, version_id)
    return repository.retire_rule_version(conn, version_id)


def _load_version(
    conn: Executor, source_type: str, version_id: str
) -> dict[str, Any] | None:
    """Load a spec version or rule version for the rollback audit/outbox rows."""
    if source_type == "specification":
        return repository.load_spec_summary(conn, version_id)
    return repository.load_rule(conn, version_id)


def _write_version_event(
    conn: Executor, source_type: str, version: dict[str, Any], correlation_id: str
) -> OutboxRow:
    """Write the applied/rollback-point version's state-change event (per
    ``sourceType``)."""
    if source_type == "specification":
        return events.write_spec_state_change_event(
            conn, version, correlation_id=correlation_id
        )
    return events.write_rule_state_change_event(
        conn, version, correlation_id=correlation_id
    )


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_promotion_requests_handler,
    handler_name="promotionRequest.list",
    auth=auth_config(),
)

create_handler = tmf_handler(
    create_promotion_request,
    idempotency=IdempotencySpec(required=True),
    handler_name="promotionRequest.create",
    auth=auth_config(),
)

item_handler = tmf_handler(
    get_promotion_request,
    handler_name="promotionRequest.item",
    auth=auth_config(),
)

approve_handler = tmf_handler(
    approve_promotion_request,
    idempotency=IdempotencySpec(required=False),
    handler_name="promotionRequest.approve",
    auth=auth_config(),
)

reject_handler = tmf_handler(
    reject_promotion_request,
    idempotency=IdempotencySpec(required=False),
    handler_name="promotionRequest.reject",
    auth=auth_config(),
)

cancel_handler = tmf_handler(
    cancel_promotion_request,
    idempotency=IdempotencySpec(required=False),
    handler_name="promotionRequest.cancel",
    auth=auth_config(),
)

rollback_handler = tmf_handler(
    rollback_promotion_request,
    idempotency=IdempotencySpec(required=False),
    handler_name="promotionRequest.rollback",
    auth=auth_config(),
)
