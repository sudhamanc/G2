"""Pure domain logic for party-account (design §3/§4 — task 3.1).

No I/O here — every function is a plain, unit-testable transformation:

- the **party-role diff** (design §3): not projected → INSERT +
  ``PartyRoleCreateEvent``; projected with differing ``attributes`` → UPDATE +
  ``PartyRoleAttributeValueChangeEvent`` carrying the changed characteristics;
  unchanged → touch only (``last_synced_at``/``updated_at``), **no event**;
- the **resolution matching** (design §4): exactly one match → resolved with
  ``systemOfRecord`` + ``lastSyncedAt``; none — including a match outside a
  PM's assigned scope (the row-filtered query simply does not return it) →
  ``unresolvable`` ``notFound``; more than one match across systems of record
  → ``unresolvable`` ``ambiguous``; **nothing is invented**;
- the **interaction type validation** (contract › PartyInteraction.type);
- the **TMF error-mapping rules** (design §12) as factory functions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "INTERACTION_TYPES",
    "RESOLUTION_REASONS",
    "RoleDiff",
    "changed_characteristics",
    "characteristic_entries",
    "command_in_progress",
    "diff_party_role",
    "forbidden",
    "invalid_input",
    "iso",
    "match_reference",
    "missing_idempotency_key",
    "not_found",
    "policy_unavailable",
    "service_unavailable",
    "source_unavailable",
    "validate_interaction_type",
    "without_none",
]

#: The interaction types (contract › PartyInteraction.type enum).
INTERACTION_TYPES: tuple[str, ...] = (
    "query",
    "appointmentRequest",
    "note",
    "call",
    "email",
    "meeting",
    "other",
)

#: The resolution reasons (contract › UnresolvableReference.reason enum).
RESOLUTION_REASONS: tuple[str, ...] = ("notFound", "ambiguous")


def without_none(resource: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None``-valued attributes from a TMF resource (test-1).

    The contracts declare every optional attribute as a **non-nullable**
    ``string``/``integer`` — an absent attribute is **omitted**, never emitted
    as ``null`` (Schemathesis ST108). This is the platform convention:
    product-ordering ``orders.py`` guards with ``if value is not None`` and
    py-common ``to_tmf_dict`` serializes with ``exclude_none=True`` ("no
    nulls"). Applied by every resource mapper (events.py, interactions.py,
    sync_runs.py) and the resolution matcher.
    """
    return {key: value for key, value in resource.items() if value is not None}


# --------------------------------------------------------------------------
# Party-role diff (design §3)
# --------------------------------------------------------------------------


def _characteristic_type(value: Any) -> str:
    """The TMF630 characteristic subtype for a JSON value."""
    if isinstance(value, bool):
        return "BooleanCharacteristic"
    if isinstance(value, int):
        return "IntegerCharacteristic"
    if isinstance(value, float):
        return "DecimalCharacteristic"
    return "StringCharacteristic"


def characteristic_entries(attributes: dict[str, Any]) -> list[dict[str, Any]]:
    """The attribute map as TMF630 ``Characteristic`` entries (the projected
    ``characteristic[]`` — the reads and the attribute-change event share it)."""
    return [
        {"@type": _characteristic_type(value), "name": name, "value": value}
        for name, value in attributes.items()
    ]


def changed_characteristics(
    projected: dict[str, Any], source: dict[str, Any]
) -> list[dict[str, Any]]:
    """The changed characteristics as TMF630 ``Characteristic`` entries.

    An attribute is *changed* when the source carries a value the projection
    does not (added) or a different one (modified). Removed attributes are not
    carried (the event names attribute *changes*; the projection keeps the
    merged attributes as the source reports them — the sync upserts the full
    attribute map).
    """
    changed: list[dict[str, Any]] = []
    for name, value in source.items():
        if name not in projected or projected[name] != value:
            changed.append(
                {
                    "@type": _characteristic_type(value),
                    "name": name,
                    "value": value,
                }
            )
    return changed


@dataclass(frozen=True)
class RoleDiff:
    """The diff outcome for one source party role.

    ``action`` is ``"insert"`` (not projected), ``"update"`` (projected,
    attributes differ — carries the changed characteristics) or ``"touch"``
    (projected, attributes unchanged — ``last_synced_at``/``updated_at``
    only, **no event**).
    """

    action: str
    changed_characteristics: list[dict[str, Any]]


def diff_party_role(
    existing: dict[str, Any] | None, source_attributes: dict[str, Any]
) -> RoleDiff:
    """The party-role diff (design §3): the event decision for one role.

    ``existing`` is the projected row (``None`` when the projection does not
    hold the role); ``source_attributes`` is the source's attribute map. The
    diff is on the ``attributes`` jsonb — the field the event is named for. A
    name/role/status change is reflected in the projection but publishes no
    event (the spec names attribute-change events only).
    """
    if existing is None:
        return RoleDiff(action="insert", changed_characteristics=[])
    projected = existing.get("attributes") or {}
    if projected != source_attributes:
        return RoleDiff(
            action="update",
            changed_characteristics=changed_characteristics(
                projected, source_attributes
            ),
        )
    return RoleDiff(action="touch", changed_characteristics=[])


def iso(value: Any) -> str | None:
    """A timestamp (or any value) as an ISO string, ``None`` passthrough.

    The single timestamp-formatting helper for the component's resource
    mappers (CR-5 — was duplicated across five modules)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Resolution matching (design §4)
# --------------------------------------------------------------------------


def match_reference(
    external_id: str,
    matches: list[dict[str, Any]],
    *,
    reference_type: str,
    id_column: str = "id",
    name_column: str = "name",
    last_synced_column: str = "last_synced_at",
) -> dict[str, Any]:
    """The resolution outcome for one reference (design §4).

    ``matches`` are the projection rows the (optionally row-filtered) ANY
    lookup returned for this external id. Exactly one match → the resolved
    reference (``@type``, ``id``, ``externalId``, ``systemOfRecord``,
    ``name``, ``lastSyncedAt``); none → ``{"reason": "notFound"}`` (a match
    outside a PM's assigned scope never reaches here — the row-filtered query
    does not return it, so it is indistinguishable from unknown, TM-PA-02);
    more than one match (across systems of record) →
    ``{"reason": "ambiguous"}``. **Nothing is invented.**
    """
    if not matches:
        return {"reason": "notFound"}
    if len(matches) > 1:
        return {"reason": "ambiguous"}
    row = matches[0]
    resolved: dict[str, Any] = {
        "@type": reference_type,
        "id": str(row[id_column]),
        "externalId": external_id,
        "systemOfRecord": str(row["system_of_record"]),
        "name": str(row[name_column]),
        "lastSyncedAt": iso(row.get(last_synced_column)),
    }
    # An absent lastSyncedAt is omitted, never emitted as null (test-1 —
    # contract › ResolvedReference.lastSyncedAt is a non-nullable string).
    return {"resolved": without_none(resolved)}


# --------------------------------------------------------------------------
# Interaction type validation (contract › PartyInteraction.type)
# --------------------------------------------------------------------------


def validate_interaction_type(value: Any) -> str:
    """The interaction type, or a TMF 400 naming the offending value."""
    if not isinstance(value, str) or value not in INTERACTION_TYPES:
        raise invalid_input(
            f"type must be one of {', '.join(INTERACTION_TYPES)}"
            + (f"; got {value!r}" if value is not None else "")
        )
    return value


# --------------------------------------------------------------------------
# TMF error-mapping rules (design §12)
# --------------------------------------------------------------------------


def invalid_input(message: str) -> TmfApiError:
    """400 ``InvalidInput`` — the message names the offending field/reference."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def missing_idempotency_key() -> TmfApiError:
    """400 ``MissingIdempotencyKey`` — a command without its required key."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="MissingIdempotencyKey",
        message="Idempotency-Key header is required for this command",
    )


def not_found(resource: str, identifier: str) -> TmfApiError:
    """404 ``NotFound`` — the message **names the id**; nothing invented."""
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        message=f"No {resource} with id '{identifier}'",
    )


def forbidden(message: str = "Access denied by policy") -> TmfApiError:
    """403 ``Forbidden`` — a Cedar deny (the helper audits it); no item data."""
    return TmfApiError(TmfErrorKind.AUTHORIZATION, message=message)


def policy_unavailable() -> TmfApiError:
    """503 ``PolicyServiceUnavailable`` — fail closed (the helper audits it)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="PolicyServiceUnavailable",
        message="The policy service is unavailable",
    )


def source_unavailable() -> TmfApiError:
    """503 ``SourceOfTruthUnavailable`` — the sync's source is down."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="SourceOfTruthUnavailable",
        message="The system of record is unavailable",
    )


def service_unavailable() -> TmfApiError:
    """503 ``ServiceUnavailable`` — OCC retries exhausted."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message="The service is temporarily unavailable; retry",
    )


def command_in_progress() -> TmfApiError:
    """503 ``CommandInProgress`` — a concurrent duplicate is still running."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="CommandInProgress",
        message="A command with this Idempotency-Key is still in progress",
    )
