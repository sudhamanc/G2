"""Unit tests for the service-catalog ``referenceData`` handlers
(add-reference-data-management, task 3.2) — the exact mirror of the
product-catalog suite for the service-catalog API.

Driven through the real router (the Lambda entry point) with the in-memory
reference-data fake, the fake policy client and the moto idempotency table —
no AWS. Covers the pinned validation order, every state-machine case, the
``23505`` → 409 mapping, the outbox exactly-one/zero counts (V-3), the
F-1/F-2/F-3 boundary pins, the fail-closed Cedar gating, the idempotency
behavior and the structural retire-never-delete (no DELETE route, no DELETE
statement — T-4/V-1).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.auth import Caller
from sc_reference_data_fakedb import ReferenceDSQL, ReferenceProvider

from service_catalog import deps, reference_data, router

BASE = "/tmf-api/serviceCatalogManagement/v5"
COLLECTION = f"{BASE}/referenceData"

ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


def _body(result: Any) -> Any:
    """The response payload — ``api.call`` returns ``(status, payload, headers)``
    with the payload already parsed; the direct-router tests get the proxy dict."""
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result["body"]) if result["body"] else None


def _create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "jeopardyCode",
        "code": "UNDERLAY_SLIP",
        "name": "Underlay slip at the customer site",
    }
    body.update(overrides)
    return body


@pytest.fixture
def rd(monkeypatch: pytest.MonkeyPatch, api: Any) -> tuple[Any, ReferenceDSQL]:
    """The full handler stack over the reference-data fake."""
    fake = ReferenceDSQL()
    deps.set_provider(ReferenceProvider(fake))
    return api, fake


def _seed(
    fake: ReferenceDSQL,
    *,
    type_: str = "jeopardyCode",
    code: str = "UNDERLAY_SLIP",
    name: str = "Underlay slip",
    status: str = "active",
) -> str:
    entry_id = str(uuid.uuid4())
    fake.entries.append(
        {
            "id": entry_id,
            "type": type_,
            "code": code,
            "name": name,
            "description": None,
            "status": status,
            "attributes": {},
            "created_by": "oo-sub",
            "created_at": "2026-12-14T09:00:00+00:00",
            "updated_at": "2026-12-14T09:00:00+00:00",
        }
    )
    return entry_id


# ==========================================================================
# Create (pinned order: authorize → parse → type → catch-all → transaction)
# ==========================================================================


def test_create_returns_201_with_location_and_active_status(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    body = _body(result)
    assert body["type"] == "jeopardyCode"
    assert body["code"] == "UNDERLAY_SLIP"
    assert body["status"] == "active"
    assert body["@type"] == "ReferenceData"
    assert body["href"] == f"{COLLECTION}/{body['id']}"
    assert result[2]["location"] == body["href"]
    # created_by is the caller's sub (server-derived, never caller-supplied).
    assert fake.entries[0]["created_by"] == "admin-sub"
    # Exactly one outbox row (V-3).
    assert len(fake.outbox) == 1
    assert fake.outbox[0]["event_type"] == "ReferenceDataStateChangeEvent"


def test_create_missing_idempotency_key_returns_400(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    result = api.call("POST", COLLECTION, _create_body())
    assert result[0] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"
    assert fake.entries == []


def test_create_idempotency_replay_returns_original_result(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    body = _create_body()
    headers = {"Idempotency-Key": "key-1"}
    first = api.call("POST", COLLECTION, body, headers=headers)
    second = api.call("POST", COLLECTION, body, headers=headers)
    assert first[0] == second[0] == 201
    assert _body(first)["id"] == _body(second)["id"]
    assert len(fake.entries) == 1
    assert len(fake.outbox) == 1


def test_create_carrying_status_is_400_naming_the_key(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(status="retired"),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "status" in _body(result)["message"]
    assert fake.entries == []


def test_create_unknown_keys_are_400_naming_the_key(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    for key in ("id", "href", "createdAt", "updatedAt", "bogus"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(**{key: "x"}),
            headers={"Idempotency-Key": "key-1"},
        )
        assert result[0] == 400, key
        assert key in _body(result)["message"], key
    assert fake.entries == []


def test_create_unknown_type_is_400_naming_the_value(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    # A cross-component type (reasonCode belongs to product-catalog) is a 400
    # naming the value — the task 3.2 requirement.
    for type_ in ("carrierPigeon", "reasonCode", "vendor", "accessProvider"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(type=type_),
            headers={"Idempotency-Key": "key-1"},
        )
        assert result[0] == 400, type_
        assert type_ in _body(result)["message"], type_
    assert fake.entries == []


def test_create_missing_type_is_400(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    body = _create_body()
    del body["type"]
    result = api.call("POST", COLLECTION, body, headers={"Idempotency-Key": "k"})
    assert result[0] == 400
    assert fake.entries == []


def test_create_catch_all_rejection_names_the_value_and_stores_nothing(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    for code in ("GENERIC", "Unknown", "Misc", "TBD"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(code=code, name="Acme Fiber"),
            headers={"Idempotency-Key": "key-1"},
        )
        assert result[0] == 400, code
        assert "Reserved catch-all" in _body(result)["message"], code
    for name in (
        "Generic",
        "GENERIC",
        "Unknown",
        "Misc",
        "ＭＩＳＣ",  # F-1: fullwidth
        "Gen\u200beric",  # F-1: zero-width space
        " Generic ",  # F-1: padded
    ):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(code="UNDERLAY_SLIP", name=name),
            headers={"Idempotency-Key": "key-1"},
        )
        assert result[0] == 400, name
        assert "Reserved catch-all" in _body(result)["message"], name
    assert fake.entries == []
    assert fake.outbox == []


def test_create_code_checked_before_name(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(code="Misc", name="Generic"),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "for code" in _body(result)["message"]


def test_create_f2_description_bound(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(description="x" * 2001),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 400
    assert "description" in _body(result)["message"]
    assert fake.entries == []


def test_create_f2_attributes_serialized_cap(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(attributes={"blob": "a" * 16000}),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(attributes={"blob": "a" * 17000}),
        headers={"Idempotency-Key": "key-2"},
    )
    assert result[0] == 400
    assert "attributes" in _body(result)["message"]


def test_create_f3_code_charset_pin(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    for code in (
        "<script>",
        "UNDERLAY SLIP",
        "underlay/slip",
        "a" * 129,
        "codé",
        "ｕｎｋｎｏｗｎ",  # F-1 fullwidth: the pin rejects it before storage
        "Gen\u200beric",  # F-1 zero-width: the pin rejects it before storage
    ):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(code=code),
            headers={"Idempotency-Key": "key-1"},
        )
        assert result[0] == 400, code
    # Every spec-scenario code matches the pin.
    for code in ("M-42", "UNDERLAY_SLIP", "SITE_ACCESS_DENIED", "ACME-FIBER"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(code=code),
            headers={"Idempotency-Key": f"key-{code}"},
        )
        assert result[0] == 201, code


def test_create_case_sensitive_uniqueness(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    for code in ("M-42", "m-42"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(code=code, name=f"Milestone {code}"),
            headers={"Idempotency-Key": f"key-{code}"},
        )
        assert result[0] == 201, code
    assert len(fake.entries) == 2


def test_create_same_code_under_another_type_is_accepted(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    for type_ in ("milestoneCode", "jeopardyCode"):
        result = api.call(
            "POST",
            COLLECTION,
            _create_body(type=type_, code="SHARED", name=f"Name {type_}"),
            headers={"Idempotency-Key": f"key-{type_}"},
        )
        assert result[0] == 201, type_
    assert len(fake.entries) == 2


def test_create_duplicate_type_code_is_409_naming_the_existing_entry(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    first = api.call(
        "POST", COLLECTION, _create_body(), headers={"Idempotency-Key": "key-1"}
    )
    assert first[0] == 201
    existing_id = _body(first)["id"]
    # A DIFFERENT key with the same (type, code) hits the UNIQUE guard.
    second = api.call(
        "POST",
        COLLECTION,
        _create_body(name="A different name"),
        headers={"Idempotency-Key": "key-2"},
    )
    assert second[0] == 409
    body = _body(second)
    assert body["reason"] == "StateConflict"
    assert existing_id in body["message"]
    assert len(fake.entries) == 1
    assert len(fake.outbox) == 1


def test_create_cedar_deny_returns_403_nothing_changed(rd: Any) -> None:
    api, fake = rd
    api.as_caller(PM)
    api.vp.decision = "EXPLICIT_DENY"
    result = api.call(
        "POST", COLLECTION, _create_body(), headers={"Idempotency-Key": "key-1"}
    )
    assert result[0] == 403
    assert _body(result)["reason"] == "Forbidden"
    assert fake.entries == []
    assert fake.outbox == []


def test_create_vp_outage_returns_503_fail_closed(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    api.vp.raises = RuntimeError("VP unavailable")
    result = api.call(
        "POST", COLLECTION, _create_body(), headers={"Idempotency-Key": "key-1"}
    )
    assert result[0] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert fake.entries == []


def test_create_requires_authentication() -> None:
    # No token at all → the handler-side auth rejects it with a TMF 401. This
    # test drives the router WITHOUT the api fixture's caller injection, so
    # the real ``authenticate`` runs (the 401 happens before any DB work).
    from galaxy_common.testing import make_api_event

    fake = ReferenceDSQL()
    deps.set_provider(ReferenceProvider(fake))
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        body=_create_body(),
        headers={"Idempotency-Key": "key-1"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    assert _body(result)["reason"]
    assert fake.entries == []


# ==========================================================================
# Read handlers (auth-only, no Cedar call)
# ==========================================================================


def test_list_returns_paging_headers_and_filters(rd: Any) -> None:
    api, fake = rd
    api.as_caller(PM)  # reads are auth-only — any role reads
    _seed(fake, type_="milestoneCode", code="M-42", name="Milestone 42")
    _seed(fake, type_="jeopardyCode", code="UNDERLAY_SLIP", name="Underlay slip")
    _seed(fake, type_="jeopardyCode", code="OLD", name="Old", status="retired")
    result = api.call("GET", COLLECTION)
    assert result[0] == 200
    assert result[2]["x-total-count"] == "3"
    assert result[2]["x-result-count"] == "3"
    # Filtered total: X-Total-Count is the FILTERED total.
    result = api.call("GET", COLLECTION, query="type=jeopardyCode")
    assert result[2]["x-total-count"] == "2"
    assert {item["code"] for item in _body(result)} == {"UNDERLAY_SLIP", "OLD"}
    # AND-combined filters.
    result = api.call("GET", COLLECTION, query="type=jeopardyCode&status=retired")
    assert result[2]["x-total-count"] == "1"
    assert _body(result)[0]["code"] == "OLD"
    # No Cedar call on reads.
    assert api.vp.calls == []


def test_list_rejects_invalid_filters(rd: Any) -> None:
    api, _ = rd
    api.as_caller(PM)
    for query in ("type=reasonCode", "type=", "status=archived", "status="):
        result = api.call("GET", COLLECTION, query=query)
        assert result[0] == 400, query


def test_list_fields_projection_and_unknown_attribute(rd: Any) -> None:
    api, fake = rd
    api.as_caller(PM)
    _seed(fake)
    result = api.call("GET", COLLECTION, query="fields=code,status")
    assert result[0] == 200
    item = _body(result)[0]
    assert set(item) == {"id", "href", "@type", "type", "code", "name", "status"}
    result = api.call("GET", COLLECTION, query="fields=bogus")
    assert result[0] == 400
    assert "bogus" in _body(result)["message"]
    # Nested member names are rejected (top-level-only rule).
    result = api.call("GET", COLLECTION, query="fields=attributes.country")
    assert result[0] == 400


def test_list_paging_is_deterministic_when_created_at_ties(rd: Any) -> None:
    # RC-1 (m-1954): rows created in one transaction share now() as
    # created_at; the collection must order by (created_at, id) so offset/limit
    # paging is stable — no skipped or duplicated entries at a page boundary.
    api, fake = rd
    api.as_caller(PM)
    older_stamp = "2026-12-14T08:00:00+00:00"
    tie_stamp = "2026-12-14T09:00:00+00:00"
    older_id = str(uuid.uuid4())
    tie_ids = sorted(str(uuid.uuid4()) for _ in range(3))

    def row(entry_id: str, code: str, name: str, stamp: str) -> dict[str, Any]:
        return {
            "id": entry_id,
            "type": "jeopardyCode",
            "code": code,
            "name": name,
            "description": None,
            "status": "active",
            "attributes": {},
            "created_by": "oo-sub",
            "created_at": stamp,
            "updated_at": stamp,
        }

    fake.entries.append(row(older_id, "OLDER", "Older", older_stamp))
    # Insert the tied rows in REVERSE id order: only the secondary id sort
    # yields the deterministic page sequence expected below.
    for idx, entry_id in enumerate(reversed(tie_ids)):
        fake.entries.append(row(entry_id, f"TIE-{idx}", f"Tie {idx}", tie_stamp))

    first = api.call("GET", COLLECTION, query="limit=2&offset=0")
    second = api.call("GET", COLLECTION, query="limit=2&offset=2")
    assert first[0] == second[0] == 200
    assert first[2]["x-total-count"] == "4"
    ids = [item["id"] for item in _body(first)]
    ids += [item["id"] for item in _body(second)]
    assert ids == [older_id, *tie_ids]
    assert len(set(ids)) == 4  # no duplicates across the page boundary


def test_get_item_returns_the_entry_and_404s(rd: Any) -> None:
    api, fake = rd
    api.as_caller(PM)
    entry_id = _seed(fake)
    result = api.call("GET", _item(entry_id))
    assert result[0] == 200
    assert _body(result)["id"] == entry_id
    assert api.vp.calls == []  # reads make no Cedar call
    result = api.call("GET", _item(str(uuid.uuid4())))
    assert result[0] == 404
    result = api.call("GET", _item("not-a-uuid"))
    assert result[0] == 404


def test_get_retired_entry_is_readable(rd: Any) -> None:
    api, fake = rd
    api.as_caller(PM)
    entry_id = _seed(fake, status="retired")
    result = api.call("GET", _item(entry_id))
    assert result[0] == 200
    assert _body(result)["status"] == "retired"


# ==========================================================================
# Patch — the state machine (every case) and the pinned detection order
# ==========================================================================


def test_patch_retirement_is_200_with_exactly_one_event(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake)
    result = api.call("PATCH", _item(entry_id), {"status": "retired"})
    assert result[0] == 200
    assert _body(result)["status"] == "retired"
    assert fake.entries[0]["status"] == "retired"
    assert len(fake.outbox) == 1
    assert fake.outbox[0]["payload"]["data"]["event"]["referenceData"]["status"] == (
        "retired"
    )


def test_patch_noop_status_reapplication_is_200_with_no_event(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake, status="active")
    result = api.call("PATCH", _item(entry_id), {"status": "active"})
    assert result[0] == 200
    assert _body(result)["status"] == "active"
    assert fake.outbox == []

    entry_id = _seed(fake, code="OLD", status="retired")
    result = api.call("PATCH", _item(entry_id), {"status": "retired"})
    assert result[0] == 200
    assert fake.outbox == []


def test_patch_reactivation_is_409_state_unchanged_no_event(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake, status="retired")
    result = api.call("PATCH", _item(entry_id), {"status": "active"})
    assert result[0] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert fake.entries[0]["status"] == "retired"  # unchanged
    assert fake.outbox == []


def test_patch_content_edit_publishes_nothing(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake)
    result = api.call(
        "PATCH",
        _item(entry_id),
        {
            "name": "Renamed after the acquisition",
            "description": "New description",
            "attributes": {"tier": 1},
        },
    )
    assert result[0] == 200
    body = _body(result)
    assert body["name"] == "Renamed after the acquisition"
    assert body["description"] == "New description"
    assert body["attributes"] == {"tier": 1}
    # Content-only patches publish NOTHING (V-3).
    assert fake.outbox == []


def test_patch_retirement_with_content_edit_carries_the_new_name(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake, name="Old name")
    result = api.call(
        "PATCH", _item(entry_id), {"name": "New name", "status": "retired"}
    )
    assert result[0] == 200
    assert len(fake.outbox) == 1
    payload = fake.outbox[0]["payload"]["data"]["event"]["referenceData"]
    assert payload["name"] == "New name"
    assert payload["status"] == "retired"


def test_patch_detection_order_immutable_before_status_rules(rd: Any) -> None:
    # A patch carrying BOTH an immutable field and status: "active" on a
    # retired entry is a 400 (step 2 wins over step 5) — design › State machine.
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake, status="retired")
    result = api.call("PATCH", _item(entry_id), {"code": "NEW", "status": "active"})
    assert result[0] == 400
    assert "immutable" in _body(result)["message"]
    assert fake.entries[0]["status"] == "retired"

    result = api.call("PATCH", _item(entry_id), {"type": "milestoneCode"})
    assert result[0] == 400


def test_patch_detection_order_null_before_everything(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake)
    result = api.call("PATCH", _item(entry_id), {"status": None})
    assert result[0] == 400
    assert "status" in _body(result)["message"]
    assert "null" in _body(result)["message"]


def test_patch_detection_order_unknown_key_before_load(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    # Unknown key on an UNKNOWN id: the payload fault (400) precedes the
    # lookup (404).
    result = api.call("PATCH", _item(str(uuid.uuid4())), {"bogus": "x"})
    assert result[0] == 400
    assert "bogus" in _body(result)["message"]


def test_patch_catch_all_name_before_load(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    # A reserved name is rejected BEFORE the lookup: unknown id + reserved
    # name → 400 (step 3 wins over step 4).
    result = api.call("PATCH", _item(str(uuid.uuid4())), {"name": "Misc"})
    assert result[0] == 400
    assert "Reserved catch-all" in _body(result)["message"]
    assert fake.outbox == []


def test_patch_unknown_id_is_404(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    result = api.call("PATCH", _item(str(uuid.uuid4())), {"name": "X"})
    assert result[0] == 404
    result = api.call("PATCH", _item("not-a-uuid"), {"name": "X"})
    assert result[0] == 404


def test_patch_cedar_deny_returns_403_before_any_load(rd: Any) -> None:
    # sr-1: authorize runs BEFORE the load — an unauthorized caller gets 403
    # even for an unknown id (no enumeration oracle).
    api, _ = rd
    api.as_caller(PM)
    api.vp.decision = "EXPLICIT_DENY"
    result = api.call("PATCH", _item(str(uuid.uuid4())), {"name": "X"})
    assert result[0] == 403


def test_patch_vp_outage_returns_503_fail_closed(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake)
    api.vp.raises = RuntimeError("VP unavailable")
    result = api.call("PATCH", _item(entry_id), {"status": "retired"})
    assert result[0] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert fake.entries[0]["status"] == "active"  # unchanged
    assert fake.outbox == []


def test_patch_concurrent_retirement_race_is_a_noop_without_second_event(
    rd: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guarded UPDATE's rowcount 0 path: a concurrent retirement committed
    # between our load and our guarded update, so the guard matches nothing →
    # 200 no-op, no second event (design › State machine).
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake, status="active")

    def lose_the_race(conn: Any, id_: str) -> int:
        for entry in fake.entries:
            if str(entry["id"]) == str(id_) and entry["status"] == "active":
                entry["status"] = "retired"
        return 0

    monkeypatch.setattr(reference_data, "retire_entry", lose_the_race)
    result = api.call("PATCH", _item(entry_id), {"status": "retired"})
    assert result[0] == 200
    assert _body(result)["status"] == "retired"
    assert fake.outbox == []


# ==========================================================================
# Structural retire-never-delete (T-4 / V-1)
# ==========================================================================


def test_no_delete_route_delete_and_put_answer_404(rd: Any) -> None:
    api, fake = rd
    api.as_caller(ADMIN)
    entry_id = _seed(fake)
    for method in ("DELETE", "PUT", "HEAD", "OPTIONS"):
        result = api.call(method, _item(entry_id))
        assert result[0] == 404, method
        result = api.call(method, COLLECTION)
        assert result[0] == 404, method
    # The entry still exists — nothing was deleted.
    assert len(fake.entries) == 1


def test_no_delete_statement_exists_in_the_module() -> None:
    # T-4: retire-never-delete is structural — no DELETE statement exists
    # anywhere in the reference-data module (the router answers 404).
    source = (
        Path(reference_data.__file__).resolve().read_text(encoding="utf-8")
    ).upper()
    assert "DELETE FROM" not in source
    assert "TRUNCATE" not in source


def test_sql_is_parameterized_only(rd: Any) -> None:
    # §8.4: values are parameters, never interpolated. Every statement the
    # module issues carries %s placeholders for its values, and the executed
    # SQL text contains no caller-supplied literal values.
    api, fake = rd
    api.as_caller(ADMIN)
    result = api.call(
        "POST",
        COLLECTION,
        _create_body(code="PARAM-CHECK", name="Param Check Milestone"),
        headers={"Idempotency-Key": "key-1"},
    )
    assert result[0] == 201
    for sql, params in fake.executed:
        assert "PARAM-CHECK" not in sql
        assert "Param Check Milestone" not in sql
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

    import service_catalog.reference_data as rd_module

    monkeypatch.setattr(rd_module, "list_handler", spy("list"))
    monkeypatch.setattr(rd_module, "create_handler", spy("create"))
    monkeypatch.setattr(rd_module, "item_handler", spy("item"))

    # The router imports the handler module lazily via importlib — the module
    # attribute is resolved at dispatch time, so the patch is seen.
    router.handler(
        {
            "requestContext": {"http": {"method": "GET", "path": COLLECTION}},
            "headers": {},
        },
        None,
    )
    router.handler(
        {
            "requestContext": {"http": {"method": "POST", "path": COLLECTION}},
            "headers": {},
        },
        None,
    )
    router.handler(
        {
            "requestContext": {"http": {"method": "GET", "path": _item("x")}},
            "headers": {},
        },
        None,
    )
    router.handler(
        {
            "requestContext": {"http": {"method": "PATCH", "path": _item("x")}},
            "headers": {},
        },
        None,
    )
    assert called == ["list", "create", "item", "item"]


def test_unmatched_reference_data_subpath_is_404(rd: Any) -> None:
    api, _ = rd
    api.as_caller(ADMIN)
    result = api.call("GET", f"{COLLECTION}/a/b")
    assert result[0] == 404


# ==========================================================================
# Composed-statement goldens (design §E.3; task 8.4)
# ==========================================================================

_ENTRY_COLUMNS_TEXT = (
    "id, type, code, name, description, status, attributes, "
    "created_by, created_at, updated_at"
)


def test_composed_statement_column_constant_is_a_tuple_with_legacy_text() -> None:
    """Task 8.4 (design §E.1(a) / §E.3): ``_ENTRY_COLUMNS`` is a tuple of
    column names whose ``", "`` join is byte-identical to the legacy text, and
    the hand-built list SQL constants are gone."""
    assert reference_data._ENTRY_COLUMNS == tuple(_ENTRY_COLUMNS_TEXT.split(", "))
    for deleted in (
        "_COUNT_BASE",
        "_SELECT_LIST_BASE",
        "_LIST_ORDER_BY",
        "_LIST_LIMIT_OFFSET",
    ):
        assert not hasattr(reference_data, deleted)


def test_composed_statement_select_constants_are_byte_identical() -> None:
    """Task 8.4 (design §E.3): the migrated SELECT constants equal the text
    captured before the migration."""
    assert reference_data._SELECT_ENTRY_BY_ID == (
        f"SELECT {_ENTRY_COLUMNS_TEXT} FROM service_catalog_reference_data "
        "WHERE id = %s"
    )
    assert reference_data._SELECT_ENTRY_BY_TYPE_CODE == (
        f"SELECT {_ENTRY_COLUMNS_TEXT} FROM service_catalog_reference_data "
        "WHERE type = %s AND code = %s"
    )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        pytest.param(
            {"type_": None, "status": None, "offset": 5, "limit": 2},
            [
                ("SELECT COUNT(*) FROM service_catalog_reference_data", ()),
                (
                    (
                        f"SELECT {_ENTRY_COLUMNS_TEXT} "
                        "FROM service_catalog_reference_data "
                        "ORDER BY created_at, id LIMIT %s OFFSET %s"
                    ),
                    (2, 5),
                ),
            ],
            id="zero-filters",
        ),
        pytest.param(
            {"type_": "jeopardyCode", "status": None, "offset": 0, "limit": 10},
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_reference_data "
                        "WHERE type = %s"
                    ),
                    ("jeopardyCode",),
                ),
                (
                    (
                        f"SELECT {_ENTRY_COLUMNS_TEXT} "
                        "FROM service_catalog_reference_data "
                        "WHERE type = %s "
                        "ORDER BY created_at, id LIMIT %s OFFSET %s"
                    ),
                    ("jeopardyCode", 10, 0),
                ),
            ],
            id="type-filter",
        ),
        pytest.param(
            {"type_": None, "status": "retired", "offset": 1, "limit": 5},
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_reference_data "
                        "WHERE status = %s"
                    ),
                    ("retired",),
                ),
                (
                    (
                        f"SELECT {_ENTRY_COLUMNS_TEXT} "
                        "FROM service_catalog_reference_data "
                        "WHERE status = %s "
                        "ORDER BY created_at, id LIMIT %s OFFSET %s"
                    ),
                    ("retired", 5, 1),
                ),
            ],
            id="status-filter",
        ),
        pytest.param(
            {"type_": "milestoneCode", "status": "active", "offset": 0, "limit": 50},
            [
                (
                    (
                        "SELECT COUNT(*) FROM service_catalog_reference_data "
                        "WHERE type = %s AND status = %s"
                    ),
                    ("milestoneCode", "active"),
                ),
                (
                    (
                        f"SELECT {_ENTRY_COLUMNS_TEXT} "
                        "FROM service_catalog_reference_data "
                        "WHERE type = %s AND status = %s "
                        "ORDER BY created_at, id LIMIT %s OFFSET %s"
                    ),
                    ("milestoneCode", "active", 50, 0),
                ),
            ],
            id="all-filters",
        ),
    ],
)
def test_composed_statement_list_entries_are_byte_identical(
    kwargs: dict[str, Any], expected: list[tuple[str, tuple[Any, ...] | None]]
) -> None:
    """Task 8.4 (design §E.1(b) / §E.3): the count and page statements composed
    by ``count_from`` + ``select_from(..., limit_offset=True)`` equal the text
    captured before the migration, with every filter value bound."""
    fake = ReferenceDSQL()
    total, entries = reference_data.list_entries(fake, **kwargs)
    assert total == 0
    assert entries == []
    assert fake.executed == expected


# ==========================================================================
# Review follow-ups (RC-4 / RC-6 — add-reference-data-management)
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


def test_create_entry_raises_explicit_error_when_reload_misses(
    rd: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # RC-6: the post-INSERT reload cannot miss in the same transaction; if it
    # ever does, raise an explicit internal error instead of returning an
    # empty dict that surfaces as a diagnostic-free KeyError 500.
    _, fake = rd
    monkeypatch.setattr(reference_data, "load_entry", lambda conn, id_: None)
    with pytest.raises(RuntimeError, match="not found after INSERT"):
        reference_data.create_entry(
            fake,
            entry_id=str(uuid.uuid4()),
            type_="jeopardyCode",
            code="RELOAD-MISS",
            name="Reload miss",
            description=None,
            attributes={},
            created_by="oo-sub",
            correlation_id="corr-rc6",
        )
