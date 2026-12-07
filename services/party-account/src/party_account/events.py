"""Event publication: EventSpec construction and the outbox → publish ordering
(design D4/§3 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per **diff outcome**
of a sync-introduced or sync-changed party role (zero for a touch-only sync —
customers and accounts write **no** outbox rows, a spec requirement). The
outbox row is written **inside the same DSQL transaction** as the projection
upsert (:class:`~galaxy_common.events.OutboxWriter`, ``assert_no_secrets``
before the row), then published right after commit through the hub publish
boundary (ADR-0001) with the dedicated M2M token (:mod:`party_account.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the sync logs and
records a ``PublishFailures`` metric and moves on — the sync run is unaffected
and the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/party-account.yaml):
``type = galaxy.party-account.<TmfEventType>``, ``source =
urn:galaxy:party-account``, ``subject`` = the **party role id**,
``correlationid`` = the sync run's correlation id, **no ``orderid``**
(non-order event), ``data.eventId`` == envelope ``id``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import setup_observability

from party_account import deps, domain, repository

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "PARTY_ROLE_ATTRIBUTE_VALUE_CHANGE",
    "PARTY_ROLE_CREATE",
    "account_to_resource",
    "customer_to_resource",
    "party_role_attribute_change_spec",
    "party_role_create_spec",
    "party_role_to_resource",
    "publish_rows",
    "write_attribute_change_event",
    "write_create_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "party-account"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "party_account_outbox"

#: The two event types (contracts/asyncapi/party-account.yaml).
PARTY_ROLE_CREATE = "PartyRoleCreateEvent"
PARTY_ROLE_ATTRIBUTE_VALUE_CHANGE = "PartyRoleAttributeValueChangeEvent"

#: The writer for this component's outbox table (validated table name).
_writer = OutboxWriter(OUTBOX_TABLE)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Resource mapping (shared by the event bodies and the read handlers)
# --------------------------------------------------------------------------


def _external_identifier(
    system_of_record: str, external_id: str, entity_type: str
) -> dict[str, Any]:
    """The TMF630 ``ExternalIdentifier`` — ``owner`` = the system of record
    (design §1: this is how every reference identifies its system of record)."""
    return {
        "@type": "ExternalIdentifier",
        "owner": system_of_record,
        "externalIdentifierType": entity_type,
        "id": external_id,
    }


def customer_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The TMF629 v5 ``Customer`` resource (contract › Customer).

    Optional attributes the projection does not carry are **omitted**, never
    emitted as ``null`` (the contract declares them non-nullable strings —
    test-1, the platform ``exclude_none`` convention)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/customer/{resource_id}",
            "@type": "Customer",
            "externalId": [
                _external_identifier(
                    str(row["system_of_record"]), str(row["external_id"]), "Customer"
                )
            ],
            "name": row["name"],
            "description": row.get("description"),
            "status": row.get("status"),
            "lastSyncedAt": _iso(row.get("last_synced_at")),
        }
    )


def party_role_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The TMF632 v5 ``PartyRole`` resource (contract › PartyRole).

    Optional attributes the projection does not carry are **omitted**, never
    emitted as ``null`` (test-1)."""
    resource_id = str(row["id"])
    attributes = row.get("attributes") or {}
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/partyRole/{resource_id}",
            "@type": "PartyRole",
            "externalId": [
                _external_identifier(
                    str(row["system_of_record"]), str(row["external_id"]), "PartyRole"
                )
            ],
            "name": row["name"],
            "role": row.get("role"),
            "customerExternalId": row.get("customer_external_id"),
            "characteristic": domain.characteristic_entries(attributes),
            "status": row.get("status"),
            "lastSyncedAt": _iso(row.get("last_synced_at")),
        }
    )


def account_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The TMF666 v5 ``Account`` resource (contract › Account).

    Optional attributes the projection does not carry are **omitted**, never
    emitted as ``null`` (test-1)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/account/{resource_id}",
            "@type": "Account",
            "externalId": [
                _external_identifier(
                    str(row["system_of_record"]), str(row["external_id"]), "Account"
                )
            ],
            "name": row["name"],
            "accountType": row.get("account_type"),
            "state": row.get("state"),
            "customerExternalId": row.get("customer_external_id"),
            "lastSyncedAt": _iso(row.get("last_synced_at")),
        }
    )


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def party_role_create_spec(*, row: dict[str, Any], base_path: str) -> EventSpec:
    """``PartyRoleCreateEvent`` — carries the **full** projected ``partyRole``
    reference (so a consumer can act without a read-back hop). ``subject`` =
    the party role id; **no ``orderid``** (non-order event)."""
    return EventSpec(
        component=COMPONENT,
        event_type=PARTY_ROLE_CREATE,
        subject=str(row["id"]),
        event={"partyRole": party_role_to_resource(row, base_path)},
        order_id=None,
    )


def party_role_attribute_change_spec(
    *,
    row: dict[str, Any],
    changed: list[dict[str, Any]],
) -> EventSpec:
    """``PartyRoleAttributeValueChangeEvent`` — carries ``{id, characteristic}``
    (the changed attributes; contract › PartyRoleAttributeValueChangeEventBody).
    ``subject`` = the party role id; **no ``orderid``**."""
    return EventSpec(
        component=COMPONENT,
        event_type=PARTY_ROLE_ATTRIBUTE_VALUE_CHANGE,
        subject=str(row["id"]),
        event={"partyRole": {"id": str(row["id"]), "characteristic": changed}},
        order_id=None,
    )


# --------------------------------------------------------------------------
# Same-transaction outbox writes (design D4)
# --------------------------------------------------------------------------


def write_create_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    base_path: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``PartyRoleCreateEvent`` outbox row **inside the caller's
    transaction** (same connection as the projection upsert)."""
    return _writer.write(
        conn,
        party_role_create_spec(row=row, base_path=base_path),
        correlation_id=correlation_id,
    )


def write_attribute_change_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    changed: list[dict[str, Any]],
    correlation_id: str,
) -> OutboxRow:
    """Write the ``PartyRoleAttributeValueChangeEvent`` outbox row **inside the
    caller's transaction**."""
    return _writer.write(
        conn,
        party_role_attribute_change_spec(row=row, changed=changed),
        correlation_id=correlation_id,
    )


# --------------------------------------------------------------------------
# Post-commit publish ordering (failure absorbed — the sweeper recovers)
# --------------------------------------------------------------------------


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed rows after the transaction; never raise.

    On success each row is marked published with the conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row
    stays unpublished and the hub sweeper recovers it; the sync run is
    unaffected (the projection already committed).
    """
    publisher = deps.get_publisher()
    for row in rows:
        try:
            publisher.publish(row.envelope)
        except HubPublishError as exc:
            _logger.warning(
                "hub publish failed; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "status": exc.status},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue
        except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
            _logger.warning(
                "hub publish errored; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue

        def work(conn: Executor, row_id: str = row.id) -> None:
            repository.mark_outbox_published(conn, row_id)

        try:
            db.transaction(work, provider=provider)
        except Exception as exc:  # noqa: BLE001 — marking is best-effort
            _logger.warning(
                "outbox publish marking failed; the sweeper will republish "
                "(consumers dedupe on eventId)",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
