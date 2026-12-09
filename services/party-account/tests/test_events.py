"""Unit tests for ``events.py`` (task 5.1).

The event-spec construction per type (subject / extensions / absence of
``orderid``), the same-transaction outbox write, the no-event branches for
customer/account and unchanged-attribute syncs, and ``assert_no_secrets``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.events import build_envelope
from galaxy_common.secrets import SecretLeakError

from party_account import events

SYSTEM = "party-simulator"
BASE_PATH = "/tmf-api/partyManagement/v5"


def _role_row() -> dict[str, Any]:
    return {
        "id": "p3a2b3d4-0000-4000-8000-000000000003",
        "external_id": "ext-party-3",
        "system_of_record": SYSTEM,
        "name": "Site Contact — Acme HQ",
        "role": "siteContact",
        "customer_external_id": "ext-cust-9",
        "attributes": {"email": "contact@acme.example"},
        "status": "active",
        "last_synced_at": datetime(2026, 12, 6, 18, 0, tzinfo=UTC),
    }


# --------------------------------------------------------------------------
# EventSpec construction per type
# --------------------------------------------------------------------------


def test_create_event_spec_subject_and_no_orderid() -> None:
    spec = events.party_role_create_spec(row=_role_row(), base_path=BASE_PATH)
    assert spec.component == "party-account"
    assert spec.event_type == "PartyRoleCreateEvent"
    assert spec.subject == "p3a2b3d4-0000-4000-8000-000000000003"
    assert spec.order_id is None  # non-order event — no orderid extension
    # The body carries the FULL projected partyRole reference.
    party_role = spec.event["partyRole"]
    assert party_role["@type"] == "PartyRole"
    assert party_role["externalId"][0]["owner"] == SYSTEM
    assert party_role["externalId"][0]["id"] == "ext-party-3"
    assert party_role["characteristic"] == [
        {
            "@type": "StringCharacteristic",
            "name": "email",
            "value": "contact@acme.example",
        }
    ]


def test_attribute_change_event_spec_carries_id_and_changed_characteristics() -> None:
    changed = [
        {
            "@type": "StringCharacteristic",
            "name": "email",
            "value": "new-site-contact@acme.example",
        }
    ]
    spec = events.party_role_attribute_change_spec(row=_role_row(), changed=changed)
    assert spec.event_type == "PartyRoleAttributeValueChangeEvent"
    assert spec.subject == "p3a2b3d4-0000-4000-8000-000000000003"
    assert spec.order_id is None
    body = spec.event["partyRole"]
    assert body["id"] == "p3a2b3d4-0000-4000-8000-000000000003"
    assert body["characteristic"] == changed


def test_envelope_invariants() -> None:
    """source = urn:galaxy:party-account; subject = the party role id;
    correlationid = the sync run's; NO orderid; data.eventId == envelope id."""
    spec = events.party_role_create_spec(row=_role_row(), base_path=BASE_PATH)
    envelope = build_envelope(spec, correlation_id="corr-sync-123")
    assert envelope["source"] == "urn:galaxy:party-account"
    assert envelope["type"] == "galaxy.party-account.PartyRoleCreateEvent"
    assert envelope["subject"] == "p3a2b3d4-0000-4000-8000-000000000003"
    assert envelope["correlationid"] == "corr-sync-123"
    assert "orderid" not in envelope  # non-order event
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["correlationId"] == "corr-sync-123"


# --------------------------------------------------------------------------
# Same-transaction outbox writes
# --------------------------------------------------------------------------


def test_write_create_event_inserts_the_outbox_row(dsql: FakeDSQL) -> None:
    row = events.write_create_event(
        dsql, row=_role_row(), base_path=BASE_PATH, correlation_id="corr-1"
    )
    stored = dsql.tables["party_account_outbox"]
    assert len(stored) == 1
    assert stored[0]["id"] == row.id
    assert stored[0]["aggregate_id"] == "p3a2b3d4-0000-4000-8000-000000000003"
    assert stored[0]["event_type"] == "PartyRoleCreateEvent"
    # The payload is the envelope (jsonb parsed by the fake).
    envelope = stored[0]["payload"]
    assert envelope["type"] == "galaxy.party-account.PartyRoleCreateEvent"


def test_write_attribute_change_event_inserts_the_outbox_row(
    dsql: FakeDSQL,
) -> None:
    changed = [
        {"@type": "StringCharacteristic", "name": "email", "value": "new@x.test"}
    ]
    events.write_attribute_change_event(
        dsql, row=_role_row(), changed=changed, correlation_id="corr-2"
    )
    stored = dsql.tables["party_account_outbox"]
    assert len(stored) == 1
    assert stored[0]["event_type"] == "PartyRoleAttributeValueChangeEvent"
    envelope = stored[0]["payload"]
    assert envelope["data"]["event"]["partyRole"]["characteristic"] == changed


def test_outbox_write_guards_against_secrets(dsql: FakeDSQL) -> None:
    """assert_no_secrets runs BEFORE any row is written (fail-closed)."""
    poisoned = _role_row()
    poisoned["attributes"] = {"api_key": "AKIAIOSFODNN7EXAMPLE"}
    with pytest.raises(SecretLeakError):
        events.write_create_event(
            dsql, row=poisoned, base_path=BASE_PATH, correlation_id="corr-3"
        )
    # No row was written.
    assert "party_account_outbox" not in dsql.tables


# --------------------------------------------------------------------------
# No-event branches (customer/account; unchanged attributes)
# --------------------------------------------------------------------------


def test_no_event_spec_exists_for_customer_or_account() -> None:
    """The module exposes event-spec builders ONLY for the two party-role
    types — customers and accounts have none (spec requirement)."""
    public = {name for name in dir(events) if name.endswith("_spec")}
    assert public == {
        "party_role_attribute_change_spec",
        "party_role_create_spec",
    }


# --------------------------------------------------------------------------
# Resource mapping (shared with the read handlers)
# --------------------------------------------------------------------------


def test_customer_and_account_resource_shapes() -> None:
    customer = events.customer_to_resource(
        {
            "id": "c1",
            "external_id": "ext-cust-9",
            "system_of_record": SYSTEM,
            "name": "Acme",
            "description": None,
            "status": "active",
            "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
        },
        "/tmf-api/customerManagement/v5",
    )
    assert customer["@type"] == "Customer"
    assert customer["href"] == "/tmf-api/customerManagement/v5/customer/c1"
    assert customer["externalId"][0]["owner"] == SYSTEM
    # test-1: an absent optional attribute is OMITTED, never emitted as null.
    assert "description" not in customer

    account = events.account_to_resource(
        {
            "id": "a1",
            "external_id": "ba-77",
            "system_of_record": SYSTEM,
            "name": "Acme Billing",
            "account_type": "billing",
            "state": "active",
            "customer_external_id": "ext-cust-9",
            "last_synced_at": None,
        },
        "/tmf-api/accountManagement/v5",
    )
    assert account["@type"] == "Account"
    # test-1: an absent optional attribute is OMITTED, never emitted as null
    # (contract › Account.lastSyncedAt is a non-nullable string).
    assert "lastSyncedAt" not in account
