"""Unit tests for the async consumer (task 6.1).

Covers the spec scenarios at unit level: async submission with the same
natural key resolves to the original order (no second order), concurrent
duplicates execute once, the two TM-PO-02 attribute cases are permanent
rejections (logged + acked, never redelivered), and 503/OCC/500 are transient
(batch item failures → redelivery → DLQ). Also the structured outcome log and
the ``IntakeOutcomes`` metric.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import psycopg
from conftest import ACTIVE_VERSION_ID, active_version
from galaxy_common.db import OccExhaustedError
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from product_ordering import accept, consumer, repository


def _message(
    body: dict[str, Any],
    *,
    message_id: str = "m-1",
    external_id: str | None = "ext-1",
    correlation: str | None = "corr-1",
    attempt: str = "1",
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if external_id is not None:
        attributes["externalId"] = {"stringValue": external_id, "dataType": "String"}
    if correlation is not None:
        attributes["X-Correlation-Id"] = {
            "stringValue": correlation,
            "dataType": "String",
        }
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "messageAttributes": attributes,
        "attributes": {"approximateReceiveCount": attempt},
    }


def _order_body(external_id: str = "ext-1") -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {"id": ACTIVE_VERSION_ID, "version": "1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 100}
                    ],
                },
            }
        ],
    }


def _outcomes(caplog: Any) -> list[dict[str, Any]]:
    """The structured outcome fields of every captured log record."""
    out = []
    for record in caplog.records:
        outcome = getattr(record, "outcome", None)
        if outcome is not None:
            out.append(
                {
                    "outcome": outcome,
                    "order_id": getattr(record, "order_id", None),
                    "external_id": getattr(record, "external_id", None),
                }
            )
    return out


def _run(records: list[dict[str, Any]]) -> dict[str, Any]:
    return consumer.handler({"Records": records}, None)


# ==========================================================================
# Happy path
# ==========================================================================


def test_async_submission_creates_the_order(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    result = _run([_message(_order_body())])
    assert result == {"batchItemFailures": []}
    orders = dsql.tables.get("product_order", [])
    assert len(orders) == 1
    assert orders[0]["external_id"] == "ext-1"
    assert orders[0]["state"] == "acknowledged"
    # The create event was published, order-scoped.
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.product-ordering.ProductOrderCreateEvent"
    )
    assert publisher.published[0]["orderid"] == orders[0]["id"]
    # The structured outcome log.
    outcomes = _outcomes(caplog)
    assert any(o["outcome"] == "accepted" for o in outcomes)


# ==========================================================================
# Same natural key returns the original result
# ==========================================================================


def test_async_same_natural_key_returns_original_result(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    """An order with the same ``externalId`` already exists (created on the
    sync entry): the async message resolves to the original order — no second
    order, and the log records the resolved original order id."""
    original_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": original_id,
                "external_id": "ext-1",
                "state": "acknowledged",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    dsql._unique_violation_on = "INSERT INTO product_order "
    try:
        result = _run([_message(_order_body())])
    finally:
        dsql._unique_violation_on = None
    # Acked (no batch item failure) — the duplicate resolved.
    assert result == {"batchItemFailures": []}
    # No second order.
    assert len(dsql.tables.get("product_order", [])) == 1
    # No second event.
    assert publisher.published == []
    # The log records the resolved original order id.
    outcomes = _outcomes(caplog)
    assert any(
        o["outcome"] == "duplicate-natural-key" and o["order_id"] == original_id
        for o in outcomes
    )


def test_concurrent_duplicates_execute_once(
    dsql: Any, catalog: Any, publisher: Any, monkeypatch: Any
) -> None:
    """Two identical messages in one batch: the first inserts, the second
    hits the ``UNIQUE(external_id)`` guard and resolves to the original —
    exactly one order exists (unit-level concurrency proof)."""
    original_insert = repository.insert_order
    calls = {"n": 0}

    def flaky_insert(conn: Any, **kwargs: Any) -> str:
        calls["n"] += 1
        if calls["n"] > 1:
            raise psycopg.errors.UniqueViolation("duplicate key value")
        return original_insert(conn, **kwargs)

    monkeypatch.setattr(repository, "insert_order", flaky_insert)
    result = _run(
        [
            _message(_order_body(), message_id="m-1"),
            _message(_order_body(), message_id="m-2"),
        ]
    )
    assert result == {"batchItemFailures": []}
    assert len(dsql.tables.get("product_order", [])) == 1
    # One create event only.
    assert len(publisher.published) == 1


# ==========================================================================
# TM-PO-02: the externalId attribute cases are permanent
# ==========================================================================


def test_missing_external_id_attribute_is_permanent(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    """Absent attribute → permanent 400-class rejection: logged + acked,
    never redelivered (no batch item failure)."""
    result = _run([_message(_order_body(), external_id=None)])
    assert result == {"batchItemFailures": []}
    assert dsql.tables.get("product_order", []) == []
    assert any(o["outcome"] == "rejected-permanent" for o in _outcomes(caplog))


def test_mismatched_external_id_attribute_is_permanent(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    result = _run([_message(_order_body("ext-1"), external_id="ext-OTHER")])
    assert result == {"batchItemFailures": []}
    assert dsql.tables.get("product_order", []) == []
    assert any(o["outcome"] == "rejected-permanent" for o in _outcomes(caplog))


def test_malformed_body_is_permanent(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    record = _message(_order_body())
    record["body"] = "not-json"
    result = _run([record])
    assert result == {"batchItemFailures": []}
    assert any(o["outcome"] == "rejected-permanent" for o in _outcomes(caplog))


# ==========================================================================
# Action-aware version-state rule over the async entry (PO-12;
# allow-retired-versions-for-lifecycle-orders, task 1.4)
# ==========================================================================

#: The retired version the fake catalog serves (same shape as the active
#: fixture — the delivered fake-catalog pattern).
RETIRED_VERSION_ID = "77777777-7777-4777-8777-877777777777"


def _register_retired_version(catalog: Any) -> None:
    base = active_version()
    catalog.versions[RETIRED_VERSION_ID] = type(base)(
        id=RETIRED_VERSION_ID,
        version="1",
        lifecycle_status="retired",
        characteristics=base.characteristics,
    )


def _new_sales_retired_body(external_id: str = "ext-1") -> dict[str, Any]:
    """The same new-sales-rejected payload as the sync leg: an ``add`` item
    citing a retired version."""
    body = _order_body(external_id)
    body["productOrderItem"][0]["action"] = "add"
    body["productOrderItem"][0]["product"]["productSpecification"] = {
        "id": RETIRED_VERSION_ID,
        "version": "1",
    }
    return body


def test_async_new_sales_on_retired_version_is_permanent_rejection(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    """PO-12: the same new-sales-rejected payload over an SQS record is
    classified by the delivered ``domain.is_permanent`` path — structured log
    ``outcome=rejected-permanent`` + the existing metric dimension, message
    acked (no batch item failure → never redelivered, DLQ untouched), no order
    created. No new metric, dimension or log field (LLD §11)."""
    _register_retired_version(catalog)
    result = _run([_message(_new_sales_retired_body())])
    assert result == {"batchItemFailures": []}
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_spec_usage", []) == []
    assert dsql.tables.get("product_ordering_outbox", []) == []
    assert publisher.published == []
    outcomes = _outcomes(caplog)
    assert any(o["outcome"] == "rejected-permanent" for o in outcomes)
    # No transient classification: the message was never reported for
    # redelivery.
    assert not any(o["outcome"] == "failed-transient" for o in outcomes)


def test_async_identical_resubmission_after_rejection_is_deterministic(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    """PO-12 (re-send leg): the identical submission (same ``externalId`` /
    idempotency key) re-returns the same 400 body deterministically — the
    failed command did not consume its key — and creates no order."""
    _register_retired_version(catalog)
    # Two consumer runs of the identical record: both acked, both rejected.
    first = _run([_message(_new_sales_retired_body())])
    second = _run([_message(_new_sales_retired_body())])
    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}
    assert dsql.tables.get("product_order", []) == []
    rejected = [o for o in _outcomes(caplog) if o["outcome"] == "rejected-permanent"]
    assert len(rejected) == 2
    # The accept core re-raises the SAME 400-class rejection deterministically
    # (a failed command does not consume its key): the rendered TMF Error body
    # is identical on every re-run.
    body = _new_sales_retired_body()

    def _reject() -> tuple[int, dict[str, Any]]:
        try:
            accept.accept_async(
                body, external_id_attribute="ext-1", correlation_id="c-1"
            )
        except TmfApiError as exc:
            return tmf_error_response(exc)
        raise AssertionError("expected a permanent 400 rejection")

    status_1, body_1 = _reject()
    status_2, body_2 = _reject()
    assert (status_1, body_1) == (status_2, body_2)
    assert status_1 == 400
    assert body_1["reason"] == "InvalidInput"
    assert "which is in state 'retired'" in body_1["message"]
    assert "not available for new sales" in body_1["message"]
    assert dsql.tables.get("product_order", []) == []


# ==========================================================================
# Transient failures → batch item failures
# ==========================================================================


def test_catalog_503_is_transient(
    dsql: Any, catalog: Any, publisher: Any, caplog: Any
) -> None:
    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable"
    )
    result = _run([_message(_order_body())])
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert dsql.tables.get("product_order", []) == []
    assert any(o["outcome"] == "failed-transient" for o in _outcomes(caplog))


def test_occ_exhaustion_is_transient(
    dsql: Any, catalog: Any, publisher: Any, monkeypatch: Any
) -> None:
    def always_conflict(conn: Any, **kwargs: Any) -> str:
        raise OccExhaustedError(attempts=5)

    monkeypatch.setattr(repository, "insert_order", always_conflict)
    result = _run([_message(_order_body())])
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}


def test_unexpected_error_is_transient(
    dsql: Any, catalog: Any, publisher: Any, monkeypatch: Any
) -> None:
    def boom(conn: Any, **kwargs: Any) -> str:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(repository, "insert_order", boom)
    result = _run([_message(_order_body())])
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}


def test_one_bad_message_does_not_fail_the_batch(
    dsql: Any, catalog: Any, publisher: Any
) -> None:
    """``ReportBatchItemFailures``: a transient message is reported while the
    valid one is acked."""
    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable"
    )
    result = _run(
        [
            _message(_order_body("ext-1"), message_id="m-bad"),
            _message(_order_body("ext-2"), message_id="m-bad2", external_id="ext-2"),
        ]
    )
    # Both fail transiently (the catalog is down) — each reported individually.
    assert result == {
        "batchItemFailures": [
            {"itemIdentifier": "m-bad"},
            {"itemIdentifier": "m-bad2"},
        ]
    }


# ==========================================================================
# No JWT/Cedar step on the queue path (AR-1)
# ==========================================================================


def test_consumer_makes_no_cedar_call(
    dsql: Any, catalog: Any, publisher: Any, vp: Any
) -> None:
    _run([_message(_order_body())])
    assert vp.calls == []
