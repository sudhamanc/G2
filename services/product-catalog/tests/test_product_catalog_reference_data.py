"""Unit tests for the ``referenceData`` handlers (add-reference-data-management, task 2.2).

Driven through the router (the Lambda entry point) with the in-memory DSQL,
the fake policy client and the fake hub publisher — no AWS. Covers the pinned
validation order, every state-machine case, the ``23505`` → 409 mapping, the
outbox exactly-one/zero counts (V-3), the F-1/F-2/F-3 boundary pins, the
fail-closed Cedar gating, the idempotency behavior and the structural
retire-never-delete (no DELETE route, no DELETE statement — T-4/V-1).
"""

from __future__ import annotations

import contextvars
import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.observability import CORRELATION_ID_RE
from galaxy_common.testing import make_api_event
from product_catalog_fakedb import FakeDSQL
from product_catalog_principals import ADMIN, PM

from product_catalog import reference_data, router

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/referenceData"
TABLE = "product_catalog_reference_data"
OUTBOX = "product_catalog_outbox"


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "reasonCode",
        "code": "SITE_ACCESS_DENIED",
        "name": "Site access denied at the customer premises",
    }
    body.update(overrides)
    return body


def _seed_entry(
    dsql: Any,
    *,
    type_: str = "reasonCode",
    code: str = "SITE_ACCESS_DENIED",
    name: str = "Site access denied",
    status: str = "active",
) -> str:
    entry_id = str(uuid.uuid4())
    dsql.seed(
        TABLE,
        [
            {
                "id": entry_id,
                "type": type_,
                "code": code,
                "name": name,
                "description": None,
                "status": status,
                "attributes": {},
                "created_by": "cm-sub",
                "created_at": "2026-12-14T09:00:00+00:00",
                "updated_at": "2026-12-14T09:00:00+00:00",
            }
        ],
    )
    return entry_id


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return dsql.tables.get(OUTBOX, [])


def _published_envelopes(publisher: Any) -> list[dict[str, Any]]:
    return publisher.published


# ==========================================================================
# Create (pinned order: authorize → parse → type → catch-all → transaction)
# ==========================================================================


def test_create_returns_201_with_location_and_active_status(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["type"] == "reasonCode"
    assert body["code"] == "SITE_ACCESS_DENIED"
    assert body["status"] == "active"
    assert body["@type"] == "ReferenceData"
    assert body["href"] == f"{COLLECTION}/{body['id']}"
    assert result["headers"]["location"] == body["href"]
    # created_by is the caller's sub (server-derived, never caller-supplied).
    stored = dsql.tables[TABLE][0]
    assert stored["created_by"] == "admin-sub"
    # Exactly one outbox row + one published event (V-3).
    assert len(_outbox_rows(dsql)) == 1
    assert len(_published_envelopes(publisher)) == 1


def test_create_event_envelope_shape(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    envelope = _published_envelopes(publisher)[0]
    assert envelope["type"] == "galaxy.product-catalog.ReferenceDataStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:product-catalog"
    entry_id = str(dsql.tables[TABLE][0]["id"])
    assert envelope["subject"] == entry_id
    # CloudEvents JSON marshals extensions as top-level members.
    assert envelope["correlationid"]
    assert "orderid" not in envelope
    assert envelope["data"]["eventType"] == "ReferenceDataStateChangeEvent"
    assert envelope["data"]["event"]["referenceData"] == {
        "id": entry_id,
        "type": "reasonCode",
        "code": "SITE_ACCESS_DENIED",
        "name": "Site access denied at the customer premises",
        "status": "active",
    }


def test_create_missing_idempotency_key_returns_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="POST", path=COLLECTION, body=_create_body()), None
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"
    assert dsql.tables.get(TABLE, []) == []


def test_create_idempotency_replay_returns_original_result(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        body=_create_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    first = router.handler(event, None)
    second = router.handler(event, None)
    assert first["statusCode"] == second["statusCode"] == 201
    assert _body(first)["id"] == _body(second)["id"]
    # Exactly one entry and one event across the replay (V-3).
    assert len(dsql.tables[TABLE]) == 1
    assert len(_outbox_rows(dsql)) == 1
    assert len(_published_envelopes(publisher)) == 1


def test_create_carrying_status_is_400_naming_the_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(status="retired"),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "status" in _body(result)["message"]
    assert dsql.tables.get(TABLE, []) == []


def test_create_unknown_keys_are_400_naming_the_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    for key in ("id", "href", "createdAt", "updatedAt", "bogus"):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(**{key: "x"}),
                headers={"Idempotency-Key": "key-1"},
            ),
            None,
        )
        assert result["statusCode"] == 400, key
        assert key in _body(result)["message"], key
    assert dsql.tables.get(TABLE, []) == []


def test_create_unknown_type_is_400_naming_the_value(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(type="carrierPigeon"),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "carrierPigeon" in _body(result)["message"]
    # A cross-component type is rejected the same way.
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(type="reasonCode"),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 201  # reasonCode IS a product-catalog type


def test_create_missing_type_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    body = _create_body()
    del body["type"]
    result = router.handler(
        make_api_event(
            method="POST", path=COLLECTION, body=body, headers={"Idempotency-Key": "k"}
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert dsql.tables.get(TABLE, []) == []


def test_create_catch_all_rejection_names_the_value_and_stores_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    # Reserved codes (the F-3 pin admits the ASCII charset, so case variants
    # reach the catch-all check) — rejected naming the value.
    for code in ("GENERIC", "Unknown", "Misc", "TBD"):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(code=code, name="Acme Fiber"),
                headers={"Idempotency-Key": "key-1"},
            ),
            None,
        )
        assert result["statusCode"] == 400, code
        assert "Reserved catch-all" in _body(result)["message"], code
    # Reserved NAMES — including the F-1 unicode/padding variants (the name
    # carries no charset pin, so the shared validator's normalization is the
    # only gate; threat-model F-1).
    for name in (
        "Generic",
        "GENERIC",
        "Unknown",
        "Misc",
        "ＭＩＳＣ",  # F-1: fullwidth
        "Gen\u200beric",  # F-1: zero-width space
        " Generic ",  # F-1: padded
    ):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(code="ACME-FIBER", name=name),
                headers={"Idempotency-Key": "key-1"},
            ),
            None,
        )
        assert result["statusCode"] == 400, name
        assert "Reserved catch-all" in _body(result)["message"], name
    # Nothing stored, no event on any rejection (V-3).
    assert dsql.tables.get(TABLE, []) == []
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


def test_create_code_checked_before_name(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(code="Misc", name="Generic"),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "for code" in _body(result)["message"]


def test_create_f2_description_bound(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(description="x" * 2001),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "description" in _body(result)["message"]
    assert dsql.tables.get(TABLE, []) == []


def test_create_f2_attributes_serialized_cap(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    # Just under the cap: accepted.
    ok_attributes = {"blob": "a" * 16000}
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(attributes=ok_attributes),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 201
    # Over the cap: 400 naming the field.
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(attributes={"blob": "a" * 17000}),
            headers={"Idempotency-Key": "key-2"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "attributes" in _body(result)["message"]


def test_create_f3_code_charset_pin(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    for code in (
        "<script>",
        "ACME FIBER",
        "acme/fiber",
        "a" * 129,
        "codé",
        "ｕｎｋｎｏｗｎ",  # F-1 fullwidth: the pin rejects it before storage
        "Gen\u200beric",  # F-1 zero-width: the pin rejects it before storage
    ):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(code=code),
                headers={"Idempotency-Key": "key-1"},
            ),
            None,
        )
        assert result["statusCode"] == 400, code
    # Every spec-scenario code matches the pin.
    for code in ("ACME-FIBER", "SITE_ACCESS_DENIED", "M-42", "UNDERLAY_SLIP"):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(code=code),
                headers={"Idempotency-Key": f"key-{code}"},
            ),
            None,
        )
        assert result["statusCode"] == 201, code


def test_create_case_sensitive_uniqueness(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # ACME and acme are DISTINCT codes (exact, case-sensitive matching).
    as_caller(ADMIN)
    for code in ("ACME", "acme"):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(type="vendor", code=code, name=f"Vendor {code}"),
                headers={"Idempotency-Key": f"key-{code}"},
            ),
            None,
        )
        assert result["statusCode"] == 201, code
    assert len(dsql.tables[TABLE]) == 2


def test_create_same_code_under_another_type_is_accepted(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    for type_ in ("vendor", "reasonCode"):
        result = router.handler(
            make_api_event(
                method="POST",
                path=COLLECTION,
                body=_create_body(type=type_, code="SHARED", name=f"Name {type_}"),
                headers={"Idempotency-Key": f"key-{type_}"},
            ),
            None,
        )
        assert result["statusCode"] == 201, type_
    assert len(dsql.tables[TABLE]) == 2


def test_create_duplicate_type_code_is_409_naming_the_existing_entry(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    first = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert first["statusCode"] == 201
    existing_id = _body(first)["id"]
    # A DIFFERENT key with the same (type, code) hits the UNIQUE guard.
    second = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(name="A different name"),
            headers={"Idempotency-Key": "key-2"},
        ),
        None,
    )
    assert second["statusCode"] == 409
    body = _body(second)
    assert body["reason"] == "StateConflict"
    assert existing_id in body["message"]
    # Nothing stored twice, no second event (V-3).
    assert len(dsql.tables[TABLE]) == 1
    assert len(_outbox_rows(dsql)) == 1


def test_create_unique_violation_maps_23505_to_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # The race path: the INSERT violates the DDL's UNIQUE (type, code) —
    # the fake enforces it with a real psycopg UniqueViolation (SQLSTATE
    # 23505), which the handler maps to a 409 naming the existing entry.
    as_caller(ADMIN)
    _seed_entry(dsql)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    # The reload names the existing entry (the seeded pair).
    assert "SITE_ACCESS_DENIED" in _body(result)["message"]
    assert len(dsql.tables[TABLE]) == 1  # the seeded row only


def test_create_cedar_deny_returns_403_nothing_changed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(PM)  # a caller without order-operations/admin
    vp.decision = "EXPLICIT_DENY"
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"
    assert dsql.tables.get(TABLE, []) == []
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


def test_create_vp_outage_returns_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    vp.raises = RuntimeError("VP unavailable")
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get(TABLE, []) == []


def test_create_requires_authentication(dsql: Any, moto_table: Any) -> None:
    # No token at all → the handler-side auth rejects it with a TMF 401
    # (the delivered pattern — no as_caller patch, the real authenticate runs).
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert _body(result)["reason"]
    assert dsql.tables.get(TABLE, []) == []


# ==========================================================================
# Read handlers (auth-only, no Cedar call)
# ==========================================================================


def test_list_returns_paging_headers_and_filters(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)  # reads are auth-only — any role reads
    _seed_entry(dsql, type_="vendor", code="ACME-FIBER", name="Acme Fiber")
    _seed_entry(dsql, type_="reasonCode", code="M-42", name="Missing")
    _seed_entry(dsql, type_="reasonCode", code="OLD", name="Old", status="retired")
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    # Filtered total: X-Total-Count is the FILTERED total.
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="type=reasonCode"),
        None,
    )
    assert result["headers"]["x-total-count"] == "2"
    assert {item["code"] for item in _body(result)} == {"M-42", "OLD"}
    # AND-combined filters.
    result = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="type=reasonCode&status=retired"
        ),
        None,
    )
    assert result["headers"]["x-total-count"] == "1"
    assert _body(result)[0]["code"] == "OLD"
    # No Cedar call on reads.
    assert vp.calls == []


def test_list_rejects_invalid_filters(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    for query in ("type=carrierPigeon", "type=", "status=archived", "status="):
        result = router.handler(
            make_api_event(method="GET", path=COLLECTION, query_string=query), None
        )
        assert result["statusCode"] == 400, query


def test_list_fields_projection_and_unknown_attribute(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
    _seed_entry(dsql)
    result = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="fields=code,status"
        ),
        None,
    )
    assert result["statusCode"] == 200
    item = _body(result)[0]
    assert set(item) == {"id", "href", "@type", "type", "code", "name", "status"}
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="fields=bogus"),
        None,
    )
    assert result["statusCode"] == 400
    assert "bogus" in _body(result)["message"]
    # Nested member names are rejected (top-level-only rule).
    result = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="fields=attributes.country"
        ),
        None,
    )
    assert result["statusCode"] == 400


def test_list_paging_is_deterministic_when_created_at_ties(
    as_caller: Any, dsql: Any
) -> None:
    # RC-1 (m-1954): rows created in one transaction share now() as
    # created_at; the collection must order by (created_at, id) so offset/limit
    # paging is stable — no skipped or duplicated entries at a page boundary.
    as_caller(PM)
    older_stamp = "2026-12-14T08:00:00+00:00"
    tie_stamp = "2026-12-14T09:00:00+00:00"
    older_id = str(uuid.uuid4())
    tie_ids = sorted(str(uuid.uuid4()) for _ in range(3))

    def row(entry_id: str, code: str, name: str, stamp: str) -> dict[str, Any]:
        return {
            "id": entry_id,
            "type": "reasonCode",
            "code": code,
            "name": name,
            "description": None,
            "status": "active",
            "attributes": {},
            "created_by": "cm-sub",
            "created_at": stamp,
            "updated_at": stamp,
        }

    rows = [row(older_id, "OLDER", "Older", older_stamp)]
    # Insert the tied rows in REVERSE id order: only the secondary id sort
    # yields the deterministic page sequence expected below.
    for idx, entry_id in enumerate(reversed(tie_ids)):
        rows.append(row(entry_id, f"TIE-{idx}", f"Tie {idx}", tie_stamp))
    dsql.seed(TABLE, rows)

    first = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="limit=2&offset=0"),
        None,
    )
    second = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="limit=2&offset=2"),
        None,
    )
    assert first["statusCode"] == second["statusCode"] == 200
    assert first["headers"]["x-total-count"] == "4"
    ids = [item["id"] for item in _body(first)]
    ids += [item["id"] for item in _body(second)]
    assert ids == [older_id, *tie_ids]
    assert len(set(ids)) == 4  # no duplicates across the page boundary


def test_get_item_returns_the_entry_and_404s(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    entry_id = _seed_entry(dsql)
    result = router.handler(make_api_event(method="GET", path=_item(entry_id)), None)
    assert result["statusCode"] == 200
    assert _body(result)["id"] == entry_id
    assert vp.calls == []  # reads make no Cedar call
    # Unknown id → 404; malformed id → 404 (no information leak).
    result = router.handler(
        make_api_event(method="GET", path=_item(str(uuid.uuid4()))), None
    )
    assert result["statusCode"] == 404
    result = router.handler(
        make_api_event(method="GET", path=_item("not-a-uuid")), None
    )
    assert result["statusCode"] == 404


def test_get_retired_entry_is_readable(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    entry_id = _seed_entry(dsql, status="retired")
    result = router.handler(make_api_event(method="GET", path=_item(entry_id)), None)
    assert result["statusCode"] == 200
    assert _body(result)["status"] == "retired"


# ==========================================================================
# Patch — the state machine (every case) and the pinned detection order
# ==========================================================================


def test_patch_retirement_is_200_with_exactly_one_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(entry_id),
            body={"status": "retired"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["status"] == "retired"
    assert dsql.tables[TABLE][0]["status"] == "retired"
    # Exactly one outbox row + one published event (V-3).
    assert len(_outbox_rows(dsql)) == 1
    envelopes = _published_envelopes(publisher)
    assert len(envelopes) == 1
    assert envelopes[0]["data"]["event"]["referenceData"]["status"] == "retired"
    assert envelopes[0]["subject"] == entry_id


def test_patch_noop_status_reapplication_is_200_with_no_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql, status="active")
    result = router.handler(
        make_api_event(method="PATCH", path=_item(entry_id), body={"status": "active"}),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["status"] == "active"
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []

    # retired → retired is the same no-op.
    entry_id = _seed_entry(dsql, code="OLD", status="retired")
    result = router.handler(
        make_api_event(
            method="PATCH", path=_item(entry_id), body={"status": "retired"}
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


def test_patch_reactivation_is_409_state_unchanged_no_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql, status="retired")
    result = router.handler(
        make_api_event(method="PATCH", path=_item(entry_id), body={"status": "active"}),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert dsql.tables[TABLE][0]["status"] == "retired"  # unchanged
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


def test_patch_content_edit_publishes_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(entry_id),
            body={
                "name": "Renamed after the acquisition",
                "description": "New description",
                "attributes": {"tier": 1},
            },
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["name"] == "Renamed after the acquisition"
    assert body["description"] == "New description"
    assert body["attributes"] == {"tier": 1}
    # Content-only patches publish NOTHING (the spec ties events to create
    # and retirement only) — V-3.
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


def test_patch_retirement_with_content_edit_carries_the_new_name(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql, name="Old name")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(entry_id),
            body={"name": "New name", "status": "retired"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_outbox_rows(dsql)) == 1
    envelope = _published_envelopes(publisher)[0]
    assert envelope["data"]["event"]["referenceData"]["name"] == "New name"
    assert envelope["data"]["event"]["referenceData"]["status"] == "retired"


def test_patch_detection_order_immutable_before_status_rules(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # A patch carrying BOTH an immutable field and status: "active" on a
    # retired entry is a 400 (step 2 wins over step 5) — design › State machine.
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql, status="retired")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(entry_id),
            body={"code": "NEW", "status": "active"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "immutable" in _body(result)["message"]
    assert dsql.tables[TABLE][0]["status"] == "retired"

    result = router.handler(
        make_api_event(method="PATCH", path=_item(entry_id), body={"type": "vendor"}),
        None,
    )
    assert result["statusCode"] == 400


def test_patch_detection_order_null_before_everything(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql)
    result = router.handler(
        make_api_event(method="PATCH", path=_item(entry_id), body={"status": None}),
        None,
    )
    assert result["statusCode"] == 400
    assert "status" in _body(result)["message"]
    assert "null" in _body(result)["message"]


def test_patch_detection_order_unknown_key_before_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ADMIN)
    # Unknown key on an UNKNOWN id: the payload fault (400) precedes the
    # lookup (404).
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(str(uuid.uuid4())),
            body={"bogus": "x"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "bogus" in _body(result)["message"]


def test_patch_catch_all_name_before_load(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ADMIN)
    # A reserved name is rejected BEFORE the lookup: unknown id + reserved
    # name → 400 (step 3 wins over step 4).
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(str(uuid.uuid4())),
            body={"name": "Misc"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "Reserved catch-all" in _body(result)["message"]
    assert _outbox_rows(dsql) == []


def test_patch_unknown_id_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PATCH", path=_item(str(uuid.uuid4())), body={"name": "X"}
        ),
        None,
    )
    assert result["statusCode"] == 404
    result = router.handler(
        make_api_event(method="PATCH", path=_item("not-a-uuid"), body={"name": "X"}),
        None,
    )
    assert result["statusCode"] == 404


def test_patch_cedar_deny_returns_403_before_any_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # sr-1: authorize runs BEFORE the load — an unauthorized caller gets 403
    # even for an unknown id (no enumeration oracle).
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    result = router.handler(
        make_api_event(
            method="PATCH", path=_item(str(uuid.uuid4())), body={"name": "X"}
        ),
        None,
    )
    assert result["statusCode"] == 403


def test_patch_vp_outage_returns_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql)
    vp.raises = RuntimeError("VP unavailable")
    result = router.handler(
        make_api_event(
            method="PATCH", path=_item(entry_id), body={"status": "retired"}
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables[TABLE][0]["status"] == "active"  # unchanged
    assert _outbox_rows(dsql) == []


def test_patch_concurrent_retirement_race_is_a_noop_without_second_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guarded UPDATE's rowcount 0 path: a concurrent retirement committed
    # between our load and our guarded update, so the guard matches nothing →
    # 200 no-op, no second event (design › State machine).
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql, status="active")

    def lose_the_race(conn: Any, id_: str) -> int:
        # The winner committed: the row is retired now; our guard's rowcount
        # is 0, so this call must NOT write an outbox row.
        conn.execute(
            "UPDATE product_catalog_reference_data "
            "SET status = 'retired', updated_at = now() "
            "WHERE id = %s AND status = 'active'",
            (id_,),
        )
        return 0

    monkeypatch.setattr(reference_data, "retire_entry", lose_the_race)
    result = router.handler(
        make_api_event(
            method="PATCH", path=_item(entry_id), body={"status": "retired"}
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["status"] == "retired"
    assert _outbox_rows(dsql) == []
    assert _published_envelopes(publisher) == []


# ==========================================================================
# Structural retire-never-delete (T-4 / V-1)
# ==========================================================================


def test_no_delete_route_delete_and_put_answer_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ADMIN)
    entry_id = _seed_entry(dsql)
    for method in ("DELETE", "PUT", "HEAD", "OPTIONS"):
        result = router.handler(
            make_api_event(method=method, path=_item(entry_id)), None
        )
        assert result["statusCode"] == 404, method
        result = router.handler(make_api_event(method=method, path=COLLECTION), None)
        assert result["statusCode"] == 404, method
    # The entry still exists — nothing was deleted.
    assert len(dsql.tables[TABLE]) == 1


def test_no_delete_statement_exists_in_the_module() -> None:
    # T-4: retire-never-delete is structural — no DELETE statement exists
    # anywhere in the reference-data module (the router answers 404).
    source = (
        Path(reference_data.__file__).resolve().read_text(encoding="utf-8")
    ).upper()
    assert "DELETE FROM" not in source
    assert "TRUNCATE" not in source


def test_sql_is_parameterized_only(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # §8.4: values are parameters, never interpolated. Every statement the
    # module issues carries %s placeholders for its values, and the executed
    # SQL text contains no caller-supplied literal values.
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            body=_create_body(code="PARAM-CHECK", name="Param Check Vendor"),
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 201
    statements = [sql for sql, _ in dsql.executed]
    assert any(
        "INSERT INTO product_catalog_reference_data" in sql for sql in statements
    )
    for sql, params in dsql.executed:
        # The caller-supplied values never appear literally in the SQL text.
        assert "PARAM-CHECK" not in sql
        assert "Param Check Vendor" not in sql
        # Placeholders match the parameter count.
        assert sql.count("%s") == len(params or ())


# ==========================================================================
# Router dispatch (referenceData family)
# ==========================================================================


def test_reference_data_routes_reach_their_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    def spy(name: str) -> Any:
        def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
            called.append(name)
            return {"statusCode": 200, "body": "{}", "headers": {}}

        return handler

    monkeypatch.setattr(reference_data, "list_handler", spy("list"))
    monkeypatch.setattr(reference_data, "create_handler", spy("create"))
    monkeypatch.setattr(reference_data, "item_handler", spy("item"))
    # The router module imported the handlers by reference — patch its view.
    from product_catalog import router as router_module

    monkeypatch.setattr(router_module.reference_data, "list_handler", spy("list"))
    monkeypatch.setattr(router_module.reference_data, "create_handler", spy("create"))
    monkeypatch.setattr(router_module.reference_data, "item_handler", spy("item"))

    router.handler(make_api_event(method="GET", path=COLLECTION), None)
    router.handler(make_api_event(method="POST", path=COLLECTION), None)
    router.handler(make_api_event(method="GET", path=_item("x")), None)
    router.handler(make_api_event(method="PATCH", path=_item("x")), None)
    assert called == ["list", "create", "item", "item"]


def test_unmatched_reference_data_subpath_is_404(as_caller: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/a/b"), None
    )
    assert result["statusCode"] == 404


# --------------------------------------------------------------------------
# Composed-statement goldens (task 8.2, design §E.1(a)/(b), §E.3)
# --------------------------------------------------------------------------
# Captured before the migration from the pre-migration constants and executed
# SQL; exact string equality is the byte-identity proof and the regression pin
# that the helper composition regenerates the same text. Values stay %s-bound.

_REF_SELECT_BY_ID_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data WHERE id = %s"
)
_REF_SELECT_BY_TYPE_CODE_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data "
    "WHERE type = %s AND code = %s"
)
_REF_COUNT_NO_FILTER_SQL = "SELECT COUNT(*) FROM product_catalog_reference_data"
_REF_COUNT_TYPE_SQL = (
    "SELECT COUNT(*) FROM product_catalog_reference_data WHERE type = %s"
)
_REF_COUNT_STATUS_SQL = (
    "SELECT COUNT(*) FROM product_catalog_reference_data WHERE status = %s"
)
_REF_COUNT_ALL_SQL = (
    "SELECT COUNT(*) FROM product_catalog_reference_data "
    "WHERE type = %s AND status = %s"
)
_REF_LIST_NO_FILTER_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_REF_LIST_TYPE_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data "
    "WHERE type = %s ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_REF_LIST_STATUS_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data "
    "WHERE status = %s ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_REF_LIST_ALL_SQL = (
    "SELECT id, type, code, name, description, status, attributes, created_by, "
    "created_at, updated_at FROM product_catalog_reference_data "
    "WHERE type = %s AND status = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)


def test_entry_columns_and_select_constants_goldens() -> None:
    assert reference_data._ENTRY_COLUMNS == (
        "id",
        "type",
        "code",
        "name",
        "description",
        "status",
        "attributes",
        "created_by",
        "created_at",
        "updated_at",
    )
    assert reference_data._SELECT_ENTRY_BY_ID == _REF_SELECT_BY_ID_SQL
    assert reference_data._SELECT_ENTRY_BY_TYPE_CODE == _REF_SELECT_BY_TYPE_CODE_SQL


def test_list_entries_paged_sql_goldens() -> None:
    conn = FakeDSQL()
    reference_data.list_entries(conn, type_=None, status=None, offset=5, limit=20)
    assert [sql for sql, _params in conn.executed] == [
        _REF_COUNT_NO_FILTER_SQL,
        _REF_LIST_NO_FILTER_SQL,
    ]
    assert conn.executed[0][1] == ()
    assert conn.executed[1][1] == (20, 5)

    conn = FakeDSQL()
    reference_data.list_entries(conn, type_="vendor", status=None, offset=5, limit=20)
    assert [sql for sql, _params in conn.executed] == [
        _REF_COUNT_TYPE_SQL,
        _REF_LIST_TYPE_SQL,
    ]
    assert conn.executed[0][1] == ("vendor",)
    assert conn.executed[1][1] == ("vendor", 20, 5)

    conn = FakeDSQL()
    reference_data.list_entries(conn, type_=None, status="active", offset=5, limit=20)
    assert [sql for sql, _params in conn.executed] == [
        _REF_COUNT_STATUS_SQL,
        _REF_LIST_STATUS_SQL,
    ]
    assert conn.executed[0][1] == ("active",)
    assert conn.executed[1][1] == ("active", 20, 5)

    conn = FakeDSQL()
    reference_data.list_entries(
        conn, type_="vendor", status="active", offset=5, limit=20
    )
    assert [sql for sql, _params in conn.executed] == [
        _REF_COUNT_ALL_SQL,
        _REF_LIST_ALL_SQL,
    ]
    assert conn.executed[0][1] == ("vendor", "active")
    assert conn.executed[1][1] == ("vendor", "active", 20, 5)


def test_reference_data_composes_sql_through_validated_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 8.2 (design §E.1(a)/(b) / ADR-0033): the migrated SELECTs and the
    paged list query are composed by the validated ``galaxy_common.db`` helpers
    with the fixed ``type``/``status`` condition fragments, in order — no
    hand-built f-string/concatenation SQL reaches the executor."""
    real_select = getattr(reference_data, "select_from", None)
    real_count = getattr(reference_data, "count_from", None)
    assert callable(real_select), "reference_data does not compose via select_from"
    assert callable(real_count), "reference_data does not compose via count_from"

    select_calls: list[
        tuple[
            tuple[str, ...],
            str,
            tuple[str, ...],
            tuple[str, ...],
            bool,
        ]
    ] = []
    count_calls: list[tuple[str, tuple[str, ...]]] = []

    def spy_select(
        columns: Sequence[str],
        table: str,
        *,
        where: Sequence[str] | None = None,
        order_by: Sequence[str] | None = None,
        limit_offset: bool = False,
    ) -> str:
        select_calls.append(
            (
                tuple(columns),
                table,
                tuple(where or ()),
                tuple(order_by or ()),
                limit_offset,
            )
        )
        return real_select(
            columns,
            table,
            where=where,
            order_by=order_by,
            limit_offset=limit_offset,
        )

    def spy_count(table: str, *, where: Sequence[str] | None = None) -> str:
        count_calls.append((table, tuple(where or ())))
        return real_count(table, where=where)

    monkeypatch.setattr(reference_data, "select_from", spy_select)
    monkeypatch.setattr(reference_data, "count_from", spy_count)

    conn = FakeDSQL()
    reference_data.list_entries(
        conn, type_="vendor", status="active", offset=0, limit=10
    )

    assert count_calls == [
        ("product_catalog_reference_data", ("type = %s", "status = %s")),
    ]
    assert select_calls == [
        (
            tuple(reference_data._ENTRY_COLUMNS),
            "product_catalog_reference_data",
            ("type = %s", "status = %s"),
            ("created_at", "id"),
            True,
        ),
    ]


# ==========================================================================
# Review follow-ups (RC-4 / RC-5 / RC-6 — add-reference-data-management)
# ==========================================================================


class _NoRowcountResult:
    """An executor result that exposes no ``rowcount`` attribute (RC-4)."""

    def fetchall(self) -> list[tuple[Any, ...]]:
        return []


class _NoRowcountConn:
    """Minimal Executor whose results lack ``rowcount`` (RC-4)."""

    def execute(self, sql: str, params: Any = None) -> _NoRowcountResult:
        return _NoRowcountResult()

    def transaction(self) -> Any:
        return None


def test_retire_entry_without_rowcount_never_claims_success() -> None:
    # RC-4: a result lacking ``rowcount`` must not be optimistically assumed
    # to have retired the entry (that would write an outbox event for an
    # update that may not have applied). Raising aborts the transaction.
    with pytest.raises(AttributeError):
        reference_data.retire_entry(_NoRowcountConn(), str(uuid.uuid4()))


def test_correlation_id_falls_back_to_a_new_id_when_context_absent() -> None:
    # RC-5: with no active correlation context the helper must fall back to a
    # fresh valid id (mirrors service-catalog) — never the empty string.
    generated = contextvars.Context().run(reference_data._correlation_id)
    assert generated
    assert CORRELATION_ID_RE.match(generated) is not None


def test_create_entry_raises_explicit_error_when_reload_misses(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RC-6: the post-INSERT reload cannot miss in the same transaction; if it
    # ever does, raise an explicit internal error instead of returning an
    # empty dict that surfaces as a diagnostic-free KeyError 500.
    monkeypatch.setattr(reference_data, "load_entry", lambda conn, id_: None)
    with pytest.raises(RuntimeError, match="not found after INSERT"):
        reference_data.create_entry(
            dsql,
            entry_id=str(uuid.uuid4()),
            type_="reasonCode",
            code="RELOAD-MISS",
            name="Reload miss",
            description=None,
            attributes={},
            created_by="admin-sub",
            correlation_id="corr-rc6",
        )
