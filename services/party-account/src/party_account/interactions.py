"""The interaction handlers (design §4/§6/§7 — task 4.4).

- ``createPartyInteraction`` — ``Idempotency-Key`` **required**; the
  ``recordPartyInteraction`` Cedar gate (admin + order-operations; deny → 403
  + audit, **no interaction recorded**); one ``party_interaction`` row in a
  ``db.transaction`` (the gateway is the duplicate-key guard — a duplicate
  returns the original result and exactly one interaction exists).
- ``listPartyInteraction`` — filters ``partyExternalId``/``orderId`` (typed
  columns, both indexed), paging + ``fields=`` + totals headers.
  Authentication-only operational records (design §6).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, ValidationError

from party_account import deps, domain, reads, repository
from party_account.config import EXTENSION_BASE_PATH, auth_config

__all__ = [
    "PartyInteractionCreate",
    "create_party_interaction",
    "create_party_interaction_handler",
    "list_party_interaction_handler",
    "record_interaction",
]

_RECORD_ACTION = "recordPartyInteraction"
_PARTY_INTERACTION = "PartyInteraction"

#: The ``fields=`` allow-list (contract › PartyInteraction — every attribute).
_INTERACTION_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "partyExternalId",
        "orderId",
        "type",
        "timestamp",
        "content",
        "recordedBy",
        "createdAt",
    }
)


class PartyInteractionCreate(BaseModel):
    """The payload to record a party interaction (closed — contract ›
    PartyInteractionCreate; an unknown key is a 400)."""

    model_config = ConfigDict(extra="forbid")

    partyExternalId: str
    orderId: str | None = None
    type: str
    timestamp: datetime | None = None
    content: str


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _interaction_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The ``PartyInteraction`` resource (contract › PartyInteraction).

    Optional attributes the row does not carry (``orderId`` when the
    interaction is not order-linked, ``recordedBy``, ``createdAt``) are
    **omitted**, never emitted as ``null`` (test-1)."""
    interaction_id = str(row["id"])
    return domain.without_none(
        {
            "id": interaction_id,
            "href": f"{EXTENSION_BASE_PATH}/partyInteraction/{interaction_id}",
            "@type": "PartyInteraction",
            "partyExternalId": row["party_external_id"],
            "orderId": row.get("order_id"),
            "type": row["type"],
            "timestamp": domain.iso(row["timestamp"]),
            "content": row["content"],
            "recordedBy": row.get("recorded_by"),
            "createdAt": domain.iso(row.get("created_at")),
        }
    )


def _recorded_by() -> str:
    """The principal that records the interaction (the verified caller; the
    queue path falls back to ``"anonymous"`` — the queue's IAM trust domain)."""
    caller = current_caller()
    return caller.subject if caller is not None else "anonymous"


def record_interaction(request: TmfRequest) -> TmfResponse:
    """The interaction-recording core (validation + insert — **no Cedar gate**).

    The sync REST entry wraps this in the ``recordPartyInteraction`` decision
    (:func:`create_party_interaction`); the async channel calls this directly
    — the queue is the authorization boundary (design §5, TM-PA-02: the async
    entry bypasses ``recordPartyInteraction``). The idempotency gateway (not
    this function) is the duplicate-key guard.
    """
    if request.json is None:
        raise domain.invalid_input("an interaction body is required")
    try:
        body = PartyInteractionCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # The type enum (an unknown type → 400 naming it).
    domain.validate_interaction_type(body.type)
    if not body.partyExternalId.strip():
        raise domain.invalid_input("partyExternalId must not be empty")
    if not body.content.strip():
        raise domain.invalid_input("content must not be empty")

    timestamp = body.timestamp or datetime.now(UTC)
    recorded_by = _recorded_by()

    def work(conn: Any) -> str:
        return repository.insert_interaction(
            conn,
            party_external_id=body.partyExternalId,
            order_id=body.orderId,
            interaction_type=body.type,
            timestamp=timestamp,
            content=body.content,
            recorded_by=recorded_by,
        )

    interaction_id = db.transaction(work, provider=deps.get_provider())
    row = db.transaction(
        lambda conn: repository.get_interaction_by_id(conn, interaction_id),
        provider=deps.get_provider(),
    )
    if row is None:
        # Defensive: the row was just inserted (read-your-write within the
        # same connection); its absence is an internal inconsistency, not a
        # client error — the handler factory contains it as a 500.
        raise RuntimeError(f"interaction {interaction_id} vanished after insert")
    return TmfResponse(201, _interaction_resource(row))


def create_party_interaction(request: TmfRequest) -> TmfResponse:
    """``POST /galaxy/party-account/v1/partyInteraction`` — the sync REST
    entry: the ``recordPartyInteraction`` Cedar gate (admin +
    order-operations; deny → 403 + audit, **no interaction recorded**) then
    the shared recording core. The async channel calls the core directly (the
    queue is the authorization boundary — design §5, TM-PA-02)."""
    # The role gate: admin + order-operations (deny → 403 + audit, no row).
    authorize(
        action=_RECORD_ACTION,
        resource=_PARTY_INTERACTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return record_interaction(request)


def list_party_interactions(request: TmfRequest) -> TmfResponse:
    """``GET /galaxy/party-account/v1/partyInteraction``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, _INTERACTION_FIELDS)
    # test-2: both filters declare minLength: 1 — an empty value is a 400.
    party_external_id = reads.parse_filter(request, "partyExternalId")
    order_id = reads.parse_filter(request, "orderId")
    total, rows = db.transaction(
        lambda conn: repository.list_interactions(
            conn,
            offset=offset,
            limit=limit,
            party_external_id=party_external_id,
            order_id=order_id,
        ),
        provider=deps.get_provider(),
    )
    items = reads.apply_fields([_interaction_resource(row) for row in rows], fields)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


# --------------------------------------------------------------------------
# tmf_handler wiring
# --------------------------------------------------------------------------

create_party_interaction_handler = tmf_handler(
    create_party_interaction,
    idempotency=IdempotencySpec(required=True),
    handler_name="partyInteraction.create",
    auth=auth_config(),
)

list_party_interaction_handler = tmf_handler(
    list_party_interactions,
    handler_name="partyInteraction.list",
    auth=auth_config(),
)
