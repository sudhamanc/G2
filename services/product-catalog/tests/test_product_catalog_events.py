"""Unit tests for the event publication module (task 5.1).

Covers the EventSpec construction (envelope invariants), the outbox write
inside the caller's transaction, and the post-commit publish ordering
(publish → mark published; a publish failure is absorbed and the sweeper
recovers).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.events import EventSpec, HubPublishError, OutboxWriter
from product_catalog_fakedb import FakeDSQL, FakeDSQLProvider

from product_catalog import events


def test_state_change_spec_envelope_invariants() -> None:
    spec = events.state_change_spec(
        spec_id="spec-1",
        name="OTT Security + DIA Bundle",
        version=2,
        family_name="Family A",
        new_status="active",
    )
    assert isinstance(spec, EventSpec)
    assert spec.component == "product-catalog"
    assert spec.event_type == "ProductSpecificationStateChangeEvent"
    assert spec.subject == "spec-1"  # subject = the version id
    assert spec.order_id is None  # no orderid extension
    assert spec.event == {
        "productSpecification": {
            "id": "spec-1",
            "name": "OTT Security + DIA Bundle",
            "version": 2,
            "familyName": "Family A",
            "lifecycleStatus": "active",
        }
    }


def test_write_state_change_event_inserts_one_outbox_row() -> None:
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn,
        spec_id="spec-1",
        name="Spec",
        version=1,
        family_name="Family A",
        new_status="test",
        correlation_id="corr-1",
    )
    outbox_rows = conn.tables["product_catalog_outbox"]
    assert len(outbox_rows) == 1
    assert outbox_rows[0]["id"] == row.id
    envelope = outbox_rows[0]["payload"]
    assert (
        envelope["type"]
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:product-catalog"
    assert envelope["subject"] == "spec-1"
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope
    assert envelope["data"]["eventId"] == envelope["id"]
    assert (
        envelope["data"]["event"]["productSpecification"]["lifecycleStatus"] == "test"
    )


def test_outbox_write_uses_the_component_table() -> None:
    # The OutboxWriter targets product_catalog_outbox (the registry name).
    writer = OutboxWriter(table=events.OUTBOX_TABLE)
    assert events.OUTBOX_TABLE == "product_catalog_outbox"
    assert writer is not None


def test_publish_state_change_publishes_and_marks_published(
    publisher: Any, dsql: FakeDSQL
) -> None:
    conn = dsql
    row = events.write_state_change_event(
        conn,
        spec_id="spec-1",
        name="Spec",
        version=1,
        family_name="Family A",
        new_status="active",
        correlation_id="corr-1",
    )
    events.publish_state_change(row, provider=FakeDSQLProvider(conn))
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == "spec-1"
    # The row is marked published.
    assert conn.tables["product_catalog_outbox"][0]["published_at"] is not None


def test_publish_state_change_absorbs_hub_error(publisher: Any, dsql: FakeDSQL) -> None:
    publisher.raises = HubPublishError(503, "hub unavailable")
    conn = dsql
    row = events.write_state_change_event(
        conn,
        spec_id="spec-1",
        name="Spec",
        version=1,
        family_name="Family A",
        new_status="active",
        correlation_id="corr-1",
    )
    # No raise — the API response is unaffected; the sweeper recovers the row.
    events.publish_state_change(row, provider=FakeDSQLProvider(conn))
    assert publisher.published == []
    # The row stays unpublished.
    assert conn.tables["product_catalog_outbox"][0].get("published_at") is None


def test_publish_state_change_absorbs_unexpected_error(
    publisher: Any, dsql: FakeDSQL
) -> None:
    publisher.raises = RuntimeError("network down")
    conn = dsql
    row = events.write_state_change_event(
        conn,
        spec_id="spec-1",
        name="Spec",
        version=1,
        family_name="Family A",
        new_status="active",
        correlation_id="corr-1",
    )
    events.publish_state_change(row, provider=FakeDSQLProvider(conn))
    assert publisher.published == []
    assert conn.tables["product_catalog_outbox"][0].get("published_at") is None


def test_component_constants() -> None:
    assert events.COMPONENT == "product-catalog"
    assert events.EVENT_TYPE == "ProductSpecificationStateChangeEvent"
