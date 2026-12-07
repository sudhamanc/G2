"""Unit tests for ``events.py`` (task 5.1): the envelope per event type
(subject/extensions/type), the two-row confirmation transaction,
publish-failure absorption, no event on any 400/409 path, and the
sentinel-secret ``caplog`` test (the secret and token appear in no log
record).
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from galaxy_common.events import HubPublishError
from galaxy_common.testing import InMemoryPublisher

from inventory_sync import events, repository


def _update(**overrides: Any) -> dict[str, Any]:
    update: dict[str, Any] = {
        "id": "upd-1",
        "idempotency_key": "key-1",
        "inventory_type": "product",
        "action": "activate",
        "order_id": "order-1",
        "order_item_id": "1",
        "site_id": "site-a",
        "inventory_item_id": None,
        "payload": {},
        "state": "accepted",
        "attempts": 1,
        "assigned_system_id": "inventory-simulator",
        "external_ref": "inv-1",
        "last_error": None,
        "confirmation_id": None,
        "created_at": "2026-12-06T18:00:00+00:00",
        "updated_at": "2026-12-06T18:00:01+00:00",
        "sent_at": "2026-12-06T18:00:01+00:00",
        "confirmed_at": None,
        "cancelled_at": None,
        "confirm_by": None,
    }
    update.update(overrides)
    return update


# --------------------------------------------------------------------------
# Envelope per event type
# --------------------------------------------------------------------------


def test_state_change_envelope() -> None:
    spec = events.state_change_spec(update=_update(), state="sent")
    assert spec.component == "inventory-sync"
    assert spec.event_type == "InventoryUpdateStateChangeEvent"
    assert spec.subject == "upd-1"  # the instruction id
    assert spec.order_id == "order-1"
    body = spec.event["inventoryUpdate"]
    assert body["id"] == "upd-1"
    assert body["state"] == "sent"
    assert body["externalRef"] == "inv-1"


def test_confirmation_specs_two_events() -> None:
    instruction_spec, state_spec = events.confirmation_specs(
        update=_update(inventory_type="product"),
        projection_entry_id="proj-1",
        confirmed_state="active",
        confirmed_at="2026-12-06T18:00:02+00:00",
    )
    assert instruction_spec.event_type == "InventoryUpdateStateChangeEvent"
    assert instruction_spec.subject == "upd-1"
    assert state_spec.event_type == "ProductStateChangeEvent"
    assert state_spec.subject == "proj-1"  # the projection entry id
    assert state_spec.order_id == "order-1"
    product = state_spec.event["product"]
    assert product["id"] == "inv-1"  # the SoT's item id
    assert product["status"] == "active"
    assert product["productOrderItem"] == [{"id": "1"}]
    assert product["place"] == [{"id": "site-a", "role": "install"}]
    assert product["confirmedAt"] == "2026-12-06T18:00:02+00:00"


def test_confirmation_specs_service_and_resource() -> None:
    _, service_spec = events.confirmation_specs(
        update=_update(inventory_type="service"),
        projection_entry_id="proj-2",
        confirmed_state="active",
        confirmed_at="2026-12-06T18:00:02+00:00",
    )
    assert service_spec.event_type == "ServiceStateChangeEvent"
    assert "service" in service_spec.event
    _, resource_spec = events.confirmation_specs(
        update=_update(inventory_type="resource"),
        projection_entry_id="proj-3",
        confirmed_state="terminated",
        confirmed_at="2026-12-06T18:00:02+00:00",
    )
    assert resource_spec.event_type == "ResourceStateChangeEvent"
    resource = resource_spec.event["resource"]
    assert resource["state"] == "terminated"
    assert resource["resourceCharacteristic"][0]["name"] == "galaxyOrderItemRef"
    # TMF639 v4 place is singular.
    assert isinstance(resource["place"], dict)


def test_envelope_extensions_and_ids(db_conn: Any) -> None:
    """The envelope invariants: orderid + correlationid extensions, source,
    data.eventId == envelope id."""
    from galaxy_common.events import build_envelope

    spec = events.state_change_spec(update=_update(), state="sent")
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.inventory-sync.InventoryUpdateStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:inventory-sync"
    assert envelope["subject"] == "upd-1"
    assert envelope["orderid"] == "order-1"
    assert envelope["correlationid"] == "corr-1"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["eventType"] == "InventoryUpdateStateChangeEvent"


# --------------------------------------------------------------------------
# The two-row confirmation transaction
# --------------------------------------------------------------------------


def test_confirmation_transaction_writes_two_rows(db_conn: Any) -> None:
    update = _update(state="sent")
    rows = events.write_confirmation_events(
        db_conn,
        update=update,
        projection_entry_id="proj-1",
        confirmed_state="active",
        confirmed_at="2026-12-06T18:00:02+00:00",
        correlation_id="corr-1",
    )
    assert len(rows) == 2
    outbox = db_conn.tables["inventory_sync_outbox"]
    assert len(outbox) == 2
    event_types = {row["event_type"] for row in outbox}
    assert event_types == {
        "InventoryUpdateStateChangeEvent",
        "ProductStateChangeEvent",
    }
    # The row id == the envelope eventId (consumers dedupe on it).
    import json

    for row in outbox:
        payload = row["payload"]
        envelope = json.loads(payload) if isinstance(payload, str) else payload
        assert row["id"] == envelope["id"]


# --------------------------------------------------------------------------
# Publish-failure absorption
# --------------------------------------------------------------------------


def test_publish_failure_is_absorbed(db_conn: Any, provider: Any) -> None:
    from inventory_sync import deps

    class RaisingPublisher:
        def publish(self, envelope: dict[str, Any]) -> None:
            raise HubPublishError(500, "hub down")

    deps.set_publisher(RaisingPublisher())
    row = events.OutboxRow(id="row-1", envelope={"id": "row-1"})
    # Never raises — the sweeper recovers.
    events.publish_rows([row], provider=provider)


def test_publish_success_marks_published(db_conn: Any, provider: Any) -> None:
    from inventory_sync import deps

    publisher = InMemoryPublisher()
    deps.set_publisher(publisher)
    db_conn.seed("inventory_sync_outbox", [{"id": "row-1", "published_at": None}])
    row = events.OutboxRow(id="row-1", envelope={"id": "row-1"})
    events.publish_rows([row], provider=provider)
    assert len(publisher.published) == 1
    assert db_conn.tables["inventory_sync_outbox"][0]["published_at"] is not None


# --------------------------------------------------------------------------
# No event on rejected transitions
# --------------------------------------------------------------------------


def test_rejected_transitions_write_no_event(db_conn: Any) -> None:
    """A lost guarded race writes nothing (the caller maps it to a no-op or
    409 — zero events for rejected transitions)."""
    update = _update(state="confirmed")
    applied = repository.confirm_from_sent(
        db_conn,
        update["id"],
        confirmation_id="conf-1",
        confirmed_at=None,  # type: ignore[arg-type]
    )
    assert not applied
    assert db_conn.tables.get("inventory_sync_outbox", []) == []


# --------------------------------------------------------------------------
# Sentinel-secret log test (T-10/T-26)
# --------------------------------------------------------------------------


def test_secret_never_appears_in_logs(
    caplog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The M2M secret and token appear in no log record on the token path."""
    from inventory_sync import deps, m2m

    sentinel_secret = "SENTINEL-m2m-secret-DO-NOT-LOG"
    sentinel_token = "SENTINEL-token-DO-NOT-LOG"

    class FakeSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {"SecretString": sentinel_secret}

    deps.set_secrets(FakeSecrets())
    m2m.reset_token_cache()

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-test")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://example.com/token")

    import urllib.request
    from unittest.mock import patch

    class FakeResponse:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            import json

            return json.dumps({"access_token": sentinel_token}).encode()

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(urllib.request, "urlopen", return_value=FakeResponse()),
    ):
        token = m2m.m2m_token_provider()()
    assert token == sentinel_token
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert sentinel_secret not in logged
    assert sentinel_token not in logged
    m2m.reset_token_cache()
