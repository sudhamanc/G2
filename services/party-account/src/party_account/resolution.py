"""The resolution handlers (design §4/§6 — tasks 4.2/4.3).

- ``resolvePartyContext`` — the order's party-context resolution: a **pure
  read** (D5 — it writes nothing, so "leaves no partial context behind" is
  structural). Boundary validation (closed Pydantic request; a malformed
  reference → 400 naming the offending reference, no result); ONE read
  transaction (``party_role``/``party_account`` ``= ANY(<refs>)`` reads);
  on the sync REST path a **User principal's** resolution query is
  **row-filtered** to the caller's effective customer coverage (direct
  assignments ∪ group-covered customers; a program manager's supervised union)
  (TM-PA-02 — an out-of-scope reference is reported ``notFound``,
  indistinguishable from unknown, so no name/existence leak); admins and the
  async/M2M path are not row-filtered.
  The sync REST entry is wrapped in the delivered ``IdempotencyGateway``
  (principal-scoped key; missing key → 400 ``MissingIdempotencyKey``; a failed
  command does not consume its key).
- ``resolveReferenceByExternalId`` — the single-reference lookup
  (``GET /reference/{resourceType}/{externalId}``). It returns the **full**
  resource, so it is **not** authentication-only: the same per-item
  ``readPartyData`` decision as the direct-item reads (TM-PA-01) — an
  unassigned PM gets a 403 with **no item data**; admins pass via
  ``adminFullAccess`` and the product-ordering M2M client via the named-Client
  permit (the Cedar policies decide; the handler makes the one decision).
"""

from __future__ import annotations

import logging
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    get_correlation,
    new_correlation_id,
    tmf_handler,
)
from pydantic import BaseModel, ConfigDict, ValidationError

from party_account import deps, domain, events, reads, repository
from party_account.config import (
    ACCOUNT_BASE_PATH,
    CUSTOMER_BASE_PATH,
    PARTY_ROLE_BASE_PATH,
    auth_config,
)

_logger = logging.getLogger(__name__)

__all__ = [
    "PartyContextReference",
    "PartyContextResolutionRequest",
    "resolve_party_context",
    "resolve_reference_by_external_id_handler",
]

#: The reference types the single-reference lookup resolves (contract ›
#: ResourceType enum).
_REFERENCE_TYPES = ("customer", "partyRole", "account")


# --------------------------------------------------------------------------
# Boundary models (closed — contract › PartyContextResolutionRequest)
# --------------------------------------------------------------------------


class PartyContextReference(BaseModel):
    """One party reference carried by an order's party context (closed)."""

    model_config = ConfigDict(extra="forbid")

    role: str | None = None
    externalId: str
    name: str | None = None


class PartyContextResolutionRequest(BaseModel):
    """An order's party context to resolve (closed — an unknown key is a 400)."""

    model_config = ConfigDict(extra="forbid")

    relatedParty: list[PartyContextReference] | None = None
    billingAccount: PartyContextReference | None = None


def _validation_error(exc: ValidationError) -> TmfApiError:
    """A Pydantic failure as a TMF 400 naming the offending reference/field."""
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    message = f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    return domain.invalid_input(message)


# --------------------------------------------------------------------------
# resolvePartyContext (pure read — design §4)
# --------------------------------------------------------------------------


def _resolution_row_filter() -> list[str] | None:
    """The row-filter for a User principal's resolution query on the sync REST
    path (TM-PA-02): the caller's **effective customer coverage** — direct
    assignments ∪ group-covered customers, plus the program manager's supervised
    union — through the same shared resolution (``reads.assigned_customers`` →
    ``galaxy_common.directory.customer_scope``, add-user-groups design ›
    Call-site switches). Admins and the async/M2M path (no verified caller) are
    not row-filtered.

    Fail closed (TM-02): a directory read failure is logged once as a warning
    with the correlation id and no customer keys, and raised as TMF 503
    ``PolicyServiceUnavailable`` (no reference data returned)."""
    if not reads.row_filter_applies():
        return None
    from galaxy_common.auth import current_caller

    caller = current_caller()
    try:
        return reads.assigned_customers(
            caller.subject if caller else "",
            caller.roles if caller else (),
        )
    except TmfApiError:
        raise
    except Exception as exc:
        correlation = get_correlation()
        correlation_id = (
            correlation.correlation_id if correlation else new_correlation_id()
        )
        _logger.warning(
            "party-context coverage lookup failed; failing closed",
            exc_info=exc,
            extra={
                "correlation_id": correlation_id,
                "action": "resolution_row_filter",
            },
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
        ) from exc


def resolve_party_context(request: TmfRequest) -> TmfResponse:
    """``POST /galaxy/party-account/v1/resolvePartyContext`` — the shared
    idempotent core (the sync REST entry wraps it in the gateway; the async
    entry calls it directly)."""
    if request.json is None:
        raise domain.invalid_input("a resolution request body is required")
    try:
        body = PartyContextResolutionRequest.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    references: list[PartyContextReference] = []
    if body.relatedParty:
        references.extend(body.relatedParty)
    if body.billingAccount is not None:
        references.append(body.billingAccount)

    # Malformed reference check: every reference carries a non-empty
    # externalId (the closed model already enforces presence; an empty string
    # is the remaining malformed case).
    for index, reference in enumerate(references):
        if not reference.externalId.strip():
            raise domain.invalid_input(
                f"references[{index}].externalId must not be empty"
            )

    party_refs = [ref for ref in (body.relatedParty or [])]
    account_refs = [body.billingAccount] if body.billingAccount is not None else []

    row_filter = _resolution_row_filter()

    def work(conn: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        role_matches = repository.party_roles_by_external_ids(
            conn,
            [ref.externalId for ref in party_refs],
            row_filter=row_filter,
        )
        account_matches = repository.accounts_by_external_ids(
            conn,
            [ref.externalId for ref in account_refs],
            row_filter=row_filter,
        )
        return role_matches, account_matches

    role_matches, account_matches = db.transaction(work, provider=deps.get_provider())

    # Group the matches per external id, then match each reference.
    roles_by_id: dict[str, list[dict[str, Any]]] = {}
    for row in role_matches:
        roles_by_id.setdefault(str(row["external_id"]), []).append(row)
    accounts_by_id: dict[str, list[dict[str, Any]]] = {}
    for row in account_matches:
        accounts_by_id.setdefault(str(row["external_id"]), []).append(row)

    resolved: list[dict[str, Any]] = []
    unresolvable: list[dict[str, Any]] = []
    for reference in party_refs:
        outcome = domain.match_reference(
            reference.externalId,
            roles_by_id.get(reference.externalId, []),
            reference_type="PartyRole",
        )
        _collect(outcome, reference, resolved, unresolvable)
    for reference in account_refs:
        outcome = domain.match_reference(
            reference.externalId,
            accounts_by_id.get(reference.externalId, []),
            reference_type="Account",
        )
        _collect(outcome, reference, resolved, unresolvable)

    return TmfResponse(200, {"resolved": resolved, "unresolvable": unresolvable})


def _collect(
    outcome: dict[str, Any],
    reference: PartyContextReference,
    resolved: list[dict[str, Any]],
    unresolvable: list[dict[str, Any]],
) -> None:
    if "resolved" in outcome:
        resolved.append(outcome["resolved"])
    else:
        unresolvable.append(
            {
                "reference": reference.model_dump(exclude_none=True, by_alias=True),
                "reason": outcome["reason"],
            }
        )


resolve_party_context_handler = tmf_handler(
    resolve_party_context,
    idempotency=IdempotencySpec(required=True),
    handler_name="partyContext.resolve",
    auth=auth_config(),
)


# --------------------------------------------------------------------------
# resolveReferenceByExternalId (per-item readPartyData gate — TM-PA-01)
# --------------------------------------------------------------------------


def _unique_match(
    rows: list[dict[str, Any]], external_id: str, resource_type: str
) -> dict[str, Any]:
    """The single projected row for an external id, or a mapped error.

    Zero matches → TMF 404 naming the id. More than one match — the same
    external id projected under two systems of record, a state the design
    explicitly allows (UNIQUE is ``(system_of_record, external_id)``) →
    TMF 409: the reference is **ambiguous**, mirroring resolvePartyContext's
    ``ambiguous`` outcome. No row is ever picked arbitrarily — an arbitrary
    pick would silently invent a reference (CR-2)."""
    if not rows:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            message=f"No {resource_type} with external id '{external_id}'",
        )
    if len(rows) > 1:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Multiple {resource_type}s with external id '{external_id}' "
                "exist across systems of record — the reference is ambiguous"
            ),
        )
    return rows[0]


def resolve_reference_by_external_id(request: TmfRequest) -> TmfResponse:
    """``GET /galaxy/party-account/v1/reference/{resourceType}/{externalId}``."""
    segments = [segment for segment in request.path.split("/") if segment]
    # .../reference/{resourceType}/{externalId}
    try:
        marker = segments.index("reference")
        resource_type = segments[marker + 1]
        external_id = segments[marker + 2]
    except (ValueError, IndexError):
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    if resource_type not in _REFERENCE_TYPES or not external_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    row: dict[str, Any]
    if resource_type == "customer":
        rows = db.transaction(
            lambda conn: repository.customers_by_external_id(conn, external_id),
            provider=deps.get_provider(),
        )
        row = _unique_match(rows, external_id, "customer")
        reads.authorize_item(str(row["id"]), str(row["external_id"]))
        resource = events.customer_to_resource(row, CUSTOMER_BASE_PATH)
    elif resource_type == "partyRole":
        rows = db.transaction(
            lambda conn: repository.party_roles_by_external_id(conn, external_id),
            provider=deps.get_provider(),
        )
        row = _unique_match(rows, external_id, "party role")
        reads.authorize_item(str(row["id"]), str(row["customer_external_id"]))
        resource = events.party_role_to_resource(row, PARTY_ROLE_BASE_PATH)
    else:  # account
        rows = db.transaction(
            lambda conn: repository.accounts_by_external_id(conn, external_id),
            provider=deps.get_provider(),
        )
        row = _unique_match(rows, external_id, "account")
        reads.authorize_item(str(row["id"]), str(row["customer_external_id"]))
        resource = events.account_to_resource(row, ACCOUNT_BASE_PATH)

    return TmfResponse(200, resource)


resolve_reference_by_external_id_handler = tmf_handler(
    resolve_reference_by_external_id,
    handler_name="reference.resolveByExternalId",
    auth=auth_config(),
)
