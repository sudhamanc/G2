"""Unit tests for the component-defined envelope extensions (add-appointment-
flowback D3 — the hub's ``systemid`` / ``externalid``).

The platform-controlled keys (``correlationid`` / ``orderid``) always win: a
caller can never override them through the ``extensions`` parameter (the
merge is ``setdefault`` under the platform map). The outbox row's stored
envelope carries the merged extensions, and the secret guard covers the full
envelope including them.
"""

from __future__ import annotations

from fakes import FakeExecutor

from galaxy_common.events import EventSpec, OutboxWriter, build_envelope

CORRELATION_ID = "corr-hub-1"


def _hub_spec(order_id: str | None = None) -> EventSpec:
    return EventSpec(  # type: ignore[arg-type]
        component="integration-hub",
        event_type="AppointmentCreateEvent",
        subject="ext-appt-1",
        event={
            "appointment": {"externalRef": "ext-appt-1"},
            "projectRef": "proj-1",
        },
        order_id=order_id,  # no orderid — the event names carry no Order
    )


def test_component_extensions_are_merged_into_the_envelope() -> None:
    """The hub's systemid/externalid ride as envelope extensions alongside
    the platform's correlationid; no orderid (order_id is None)."""
    envelope = build_envelope(
        _hub_spec(),
        correlation_id=CORRELATION_ID,
        extensions={"systemid": "ext-sched", "externalid": "ext-appt-1"},
    )
    assert envelope["systemid"] == "ext-sched"
    assert envelope["externalid"] == "ext-appt-1"
    assert envelope["correlationid"] == CORRELATION_ID
    assert "orderid" not in envelope
    assert envelope["type"] == "galaxy.integration-hub.AppointmentCreateEvent"
    assert envelope["source"] == "urn:galaxy:integration-hub"


def test_platform_controlled_keys_cannot_be_overridden() -> None:
    """A caller-supplied ``correlationid`` extension is ignored — the
    platform map is seeded first and the merge is ``setdefault``. The same
    holds for ``orderid`` **when the platform sets it** (``order_id`` is not
    None); when ``order_id`` is None the platform sets no orderid and a
    caller-supplied one would merge (the hub never passes one — the boundary
    accepts a stray orderid only on non-order event names, publish.py rule
    4; pinned here so the nuance is visible)."""
    envelope = build_envelope(
        _hub_spec(),
        correlation_id=CORRELATION_ID,
        extensions={
            "correlationid": "corr-spoofed",
            "systemid": "ext-sched",
        },
    )
    assert envelope["correlationid"] == CORRELATION_ID  # not the spoof
    assert envelope["systemid"] == "ext-sched"  # the legitimate one merges

    # With a platform orderid, the caller's orderid loses.
    with_order = build_envelope(
        _hub_spec(order_id="ord-real"),  # type: ignore[arg-type]
        correlation_id=CORRELATION_ID,
        extensions={"orderid": "ord-spoofed"},
    )
    assert with_order["orderid"] == "ord-real"


def test_outbox_row_envelope_carries_the_extensions() -> None:
    """The stored outbox row's envelope (the sweeper republishes it verbatim)
    carries the merged component extensions."""
    conn = FakeExecutor()
    writer = OutboxWriter(table="hub_outbox")
    row = writer.write(
        conn,
        _hub_spec(),
        correlation_id=CORRELATION_ID,
        extensions={"systemid": "ext-sched", "externalid": "ext-appt-1"},
    )
    assert row.envelope["systemid"] == "ext-sched"
    assert row.envelope["externalid"] == "ext-appt-1"
    assert row.envelope["correlationid"] == CORRELATION_ID
    assert row.id == row.envelope["id"]  # one id for dedupe
    # The INSERT targets the component-prefixed table.
    assert any(sql.startswith("INSERT INTO hub_outbox") for sql, _ in conn.executed)


def test_no_extensions_parameter_behaves_as_before() -> None:
    """Additive change: without ``extensions`` the envelope is exactly the
    delivered shape (regression guard for every existing producer)."""
    envelope = build_envelope(_hub_spec(), correlation_id=CORRELATION_ID)
    assert envelope["correlationid"] == CORRELATION_ID
    assert "systemid" not in envelope
    assert "externalid" not in envelope
    assert "orderid" not in envelope
