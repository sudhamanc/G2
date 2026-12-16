"""Unit tests for galaxy_common.events (tasks 5.1, 5.2).

No bus: the Publisher is a protocol and the tests use the in-memory fake from
``fakes`` / an inline collector. The outbox write is proven atomic with the
``FakeExecutor`` commit/rollback records.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes import FakeExecutor

from galaxy_common.events import (
    OUTBOX_DDL,
    EventSpec,
    OutboxWriter,
    build_envelope,
    tmf_event_payload,
)
from galaxy_common.secrets import SecretLeakError

CORRELATION_ID = "corr-abc-123"


def _spec(**overrides: Any) -> EventSpec:
    base: dict[str, Any] = {
        "component": "product-ordering",
        "event_type": "ProductOrderStateChangeEvent",
        "subject": "po-1",
        "event": {"productOrder": {"id": "po-1", "state": "accepted"}},
        "order_id": "ord-1",
    }
    base.update(overrides)
    return EventSpec(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 5.1 — envelope and payload builders
# --------------------------------------------------------------------------


def test_envelope_fields() -> None:
    """The product-ordering example: type, subject, source, extensions."""
    envelope = build_envelope(_spec(), correlation_id=CORRELATION_ID)

    assert envelope["specversion"] == "1.0"
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    assert envelope["subject"] == "po-1"
    assert envelope["source"]  # non-empty
    assert envelope["source"] == "urn:galaxy:product-ordering"
    # Extensions populated with the request's correlation id and the order id.
    assert envelope["correlationid"] == CORRELATION_ID
    assert envelope["orderid"] == "ord-1"
    # Envelope id == payload eventId (one id for dedupe).
    assert envelope["id"] == envelope["data"]["eventId"]


def test_envelope_omits_orderid_when_none() -> None:
    """The orderid extension is omitted when order_id is None."""
    envelope = build_envelope(_spec(order_id=None), correlation_id=CORRELATION_ID)
    assert "orderid" not in envelope
    assert envelope["correlationid"] == CORRELATION_ID


def test_payload_fields() -> None:
    """The payload carries non-empty eventId/eventTime/eventType/correlationId."""
    payload = tmf_event_payload(_spec(), correlation_id=CORRELATION_ID)

    assert payload["eventId"]
    assert payload["eventTime"]
    assert payload["eventType"] == "ProductOrderStateChangeEvent"
    assert payload["correlationId"] == CORRELATION_ID
    assert payload["event"] == {"productOrder": {"id": "po-1", "state": "accepted"}}


def test_envelope_carries_correlationid() -> None:
    """The published envelope's correlationid extension equals the origin id."""
    envelope = build_envelope(_spec(), correlation_id=CORRELATION_ID)
    assert envelope["correlationid"] == CORRELATION_ID


# --------------------------------------------------------------------------
# 5.2 — OutboxWriter: atomic commit, rollback, secret guard, table validation
# --------------------------------------------------------------------------


def test_atomic_commit_both_rows() -> None:
    """A committed transaction leaves the state change AND one outbox row."""
    conn = FakeExecutor()
    writer = OutboxWriter()

    def work(_conn: Any) -> None:
        _conn.execute(
            "UPDATE product_order SET state = %s WHERE id = %s", ("processing", "po-1")
        )
        writer.write(_conn, _spec(), correlation_id=CORRELATION_ID)

    from galaxy_common.db import transaction

    transaction(work, provider=_FixedProvider(conn), retry=None, sleep=lambda _s: None)

    # The state change and exactly one outbox INSERT are both committed.
    committed_sql = [sql for sql, _ in conn.committed]
    assert any("UPDATE product_order" in sql for sql in committed_sql)
    outbox_inserts = [
        sql for sql in committed_sql if sql.startswith("INSERT INTO outbox")
    ]
    assert len(outbox_inserts) == 1
    # Nothing was rolled back.
    assert conn.rolled_back == []


def test_rollback_no_orphan_event() -> None:
    """A failed transaction leaves neither the state change nor an outbox row."""
    conn = FakeExecutor()
    writer = OutboxWriter()

    def work(_conn: Any) -> None:
        _conn.execute(
            "UPDATE product_order SET state = %s WHERE id = %s", ("processing", "po-1")
        )
        writer.write(_conn, _spec(), correlation_id=CORRELATION_ID)
        raise RuntimeError("boom before commit")

    from galaxy_common.db import transaction

    with pytest.raises(RuntimeError):
        transaction(
            work, provider=_FixedProvider(conn), retry=None, sleep=lambda _s: None
        )

    # Neither the state change nor the outbox row was committed; both rolled back.
    assert conn.committed == []
    rolled_back_sql = [sql for sql, _ in conn.rolled_back]
    assert any("UPDATE product_order" in sql for sql in rolled_back_sql)
    assert any(sql.startswith("INSERT INTO outbox") for sql in rolled_back_sql)


def test_secret_shaped_payload_raises_and_writes_no_row() -> None:
    """A secret-shaped payload raises SecretLeakError with no row written."""
    conn = FakeExecutor()
    writer = OutboxWriter()
    # A 40-char base64 secret access key smuggled into the event body.
    secret_spec = _spec(
        event={"productOrder": {"apiKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}}
    )

    with pytest.raises(SecretLeakError):
        writer.write(conn, secret_spec, correlation_id=CORRELATION_ID)

    # No outbox row was written (fail-closed, before any INSERT).
    assert not any(sql.startswith("INSERT INTO outbox") for sql, _ in conn.executed)


def test_secret_in_orderid_extension_raises_and_writes_no_row() -> None:
    """SEC-01: the guard covers the full envelope — a secret-shaped value placed
    *only* in the caller-derived ``orderid`` extension is rejected too."""
    conn = FakeExecutor()
    writer = OutboxWriter()
    secret_spec = _spec(
        event={"productOrder": {"id": "po-1"}},
        order_id="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # 40-char secret
    )

    with pytest.raises(SecretLeakError):
        writer.write(conn, secret_spec, correlation_id=CORRELATION_ID)

    # No outbox row was written (fail-closed, before any INSERT).
    assert not any(sql.startswith("INSERT INTO outbox") for sql, _ in conn.executed)


def test_invalid_table_name_rejected() -> None:
    """Table names are validated; anything but ^[a-z_][a-z0-9_]*$ is rejected."""
    for bad in [
        "Outbox",
        "out box",
        "outbox; DROP TABLE x",
        "1outbox",
        "out-box",
        "",
        "out.box",
    ]:
        with pytest.raises(ValueError):
            OutboxWriter(table=bad)
    # Valid names are accepted.
    OutboxWriter(table="outbox")
    OutboxWriter(table="product_ordering_outbox")


def test_outbox_insert_text_is_byte_identical_to_legacy_form() -> None:
    """Task 1.3 golden: the INSERT composed through the validated
    ``insert_into`` helper (ADR-0033) is byte-identical to the legacy
    f-string form it replaced — behavior preservation is text identity."""
    conn = FakeExecutor()
    writer = OutboxWriter()
    writer.write(conn, _spec(), correlation_id=CORRELATION_ID)
    sql, params = conn.executed[-1]
    assert (
        sql == "INSERT INTO outbox (id, aggregate_id, event_type, payload) "
        "VALUES (%s, %s, %s, %s)"
    )
    assert params is not None
    assert len(params) == 4


def test_outbox_ddl_is_dsql_conformant() -> None:
    """One statement per migration file; jsonb payload never indexed."""
    assert len(OUTBOX_DDL) == 2
    create_table, create_index = OUTBOX_DDL
    assert create_table.strip().upper().startswith("CREATE TABLE")
    assert "payload      jsonb NOT NULL" in create_table
    assert create_index.strip().upper().startswith("CREATE INDEX ASYNC")
    assert "published_at" in create_index


class _FixedProvider:
    """ConnectionProvider returning one fixed connection."""

    def __init__(self, conn: FakeExecutor) -> None:
        self.conn = conn

    def connect(self) -> FakeExecutor:
        return self.conn


# --------------------------------------------------------------------------
# m-0030/m-0031 regression: controlled 40-char identifiers vs real secrets
# --------------------------------------------------------------------------


def test_40char_event_name_records_successfully() -> None:
    """Board ruling m-0030/m-0031: a 40-character TMF event name (a controlled
    catalog identifier) records successfully — the bare-40-char token pattern
    must not reject the platform's own contract example."""
    event_name = "ProductSpecificationLifecycleChangeEvent"
    assert len(event_name) == 40
    conn = FakeExecutor()
    writer = OutboxWriter()
    spec = _spec(
        component="product-catalog",
        event_type=event_name,
        subject="ps-42",
        event={"productSpecification": {"id": "ps-42", "lifecycleStatus": "active"}},
        order_id=None,
    )
    row = writer.write(conn, spec, correlation_id=CORRELATION_ID)
    assert row.id  # the row was written (no SecretLeakError)
    assert any(sql.startswith("INSERT INTO outbox") for sql, _ in conn.executed)


def test_40char_secret_in_payload_still_rejected_with_identifier_skip() -> None:
    """The identifier skip applies to the controlled values ONLY: a real
    40-char base64 secret embedded in the event body is still rejected."""
    conn = FakeExecutor()
    writer = OutboxWriter()
    spec = _spec(
        component="product-catalog",
        event_type="ProductSpecificationLifecycleChangeEvent",  # 40 chars, allowed
        subject="ps-42",
        event={"credentials": {"secretAccessKey": SECRET_ACCESS_KEY_40}},
        order_id=None,
    )
    with pytest.raises(SecretLeakError):
        writer.write(conn, spec, correlation_id=CORRELATION_ID)
    assert not any(sql.startswith("INSERT INTO outbox") for sql, _ in conn.executed)


def test_40char_secret_in_extension_still_rejected_with_identifier_skip() -> None:
    """A secret-shaped value in an extension is rejected even when the
    envelope's controlled identifiers are skipped (all other patterns apply)."""
    conn = FakeExecutor()
    writer = OutboxWriter()
    spec = _spec(
        component="product-catalog",
        event_type="ProductSpecificationLifecycleChangeEvent",
        subject="ps-42",
        event={"productSpecification": {"id": "ps-42"}},
        order_id=ACCESS_KEY_ID_20,  # AKIA… — the prefixed pattern still fires
    )
    with pytest.raises(SecretLeakError):
        writer.write(conn, spec, correlation_id=CORRELATION_ID)


SECRET_ACCESS_KEY_40 = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
ACCESS_KEY_ID_20 = "AKIAIOSFODNN7EXAMPLE"
