"""serviceSpecification handlers through the router (task 4.2)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from conftest import BASE, Api

SPECS = "serviceSpecification"


def create(api: Api, key: str | None = None, **kw: Any) -> dict[str, Any]:
    body = {"name": "Managed SD-WAN Site", "serviceRole": "CFS", **kw}
    status, out, _ = api.call(
        "POST", SPECS, body, headers={"Idempotency-Key": key or str(uuid.uuid4())}
    )
    assert status == 201, out
    return out  # type: ignore[no-any-return]


def patch(
    api: Api, spec_id: str, body: dict[str, Any], query: str = ""
) -> tuple[int, Any, dict[str, str]]:
    return api.call("PATCH", f"{SPECS}/{spec_id}", body, query=query)


def promote(api: Api, spec_id: str, *states: str) -> None:
    for state in states:
        assert patch(api, spec_id, {"lifecycleStatus": state})[0] == 200


# -- create ----------------------------------------------------------------------------------


def test_create_returns_201_location_and_tmf_identity(api: Api) -> None:
    status, body, headers = api.call(
        "POST",
        SPECS,
        {"name": "n", "serviceRole": "RFS", "description": "d"},
        headers={"Idempotency-Key": "c1"},
    )
    assert status == 201
    assert (
        body["href"]
        == f"{BASE}/serviceSpecification/{body['id']}"
        == headers["location"]
    )
    assert (
        body["@type"] == "ServiceSpecification" and body["lifecycleStatus"] == "draft"
    )
    assert (body["serviceRole"], body["version"], body["fulfillable"]) == (
        "RFS",
        1,
        False,
    )


def test_create_requires_an_idempotency_key(api: Api) -> None:
    status, body, _ = api.call("POST", SPECS, {"name": "n", "serviceRole": "CFS"})
    assert (status, body["reason"]) == (400, "MissingIdempotencyKey")
    assert api.store.specs == {}


def test_resubmission_with_the_same_key_returns_the_original_result(api: Api) -> None:
    first = create(api, "same-key")
    status, second, _ = api.call(
        "POST",
        SPECS,
        {"name": "n", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "same-key"},
    )
    assert status == 201 and second == first and len(api.store.specs) == 1


def test_different_keys_create_separate_resources(api: Api) -> None:
    a, b = create(api, "k-a"), create(api, "k-b")
    assert (
        a["id"] != b["id"]
        and (a["version"], b["version"]) == (1, 2)
        and len(api.store.specs) == 2
    )


def test_a_failed_create_does_not_consume_its_key(api: Api) -> None:
    bad = api.call("POST", SPECS, {"name": "n"}, headers={"Idempotency-Key": "retry"})
    assert bad[0] == 400
    assert (
        api.call(
            "POST",
            SPECS,
            {"name": "n", "serviceRole": "CFS"},
            headers={"Idempotency-Key": "retry"},
        )[0]
        == 201
    )


@pytest.mark.parametrize(
    "body",
    [{"name": "n", "serviceRole": "CFS", "lifecycleStatus": "active"}, {"name": "n", "serviceRole": "CFS", "id": "x"},
     {"name": "n", "serviceRole": "XFS"}, {"serviceRole": "CFS"}, {"name": "n", "serviceRole": "CFS", "version": 0}],
)  # fmt: skip
def test_invalid_create_payloads_are_400_and_create_nothing(
    api: Api, body: dict[str, Any]
) -> None:
    status, err, _ = api.call("POST", SPECS, body, headers={"Idempotency-Key": "bad"})
    assert (status, err["reason"]) == (400, "InvalidInput") and api.store.specs == {}


def test_missing_and_non_object_bodies_are_400(api: Api) -> None:
    assert api.call("POST", SPECS, headers={"Idempotency-Key": "e1"})[0] == 400
    assert (
        api.call("POST", SPECS, raw_body="[1]", headers={"Idempotency-Key": "e2"})[0]
        == 400
    )
    assert (
        api.call("POST", SPECS, raw_body="{nope", headers={"Idempotency-Key": "e3"})[0]
        == 400
    )


def test_explicit_duplicate_version_is_409_already_processed(api: Api) -> None:
    create(api, version=3)
    status, err, _ = api.call(
        "POST",
        SPECS,
        {"name": "Managed SD-WAN Site", "serviceRole": "CFS", "version": 3},
        headers={"Idempotency-Key": "dup"},
    )
    assert (status, err["reason"]) == (409, "AlreadyProcessed")


# -- collection --------------------------------------------------------------------------------


def test_collection_reports_totals_in_headers(api: Api) -> None:
    for i in range(5):
        create(api, name=f"spec {i}", familyName=f"fam {i}")
    status, body, headers = api.call("GET", SPECS, query="offset=1&limit=2")
    assert status == 200 and len(body) == 2
    assert (headers["x-total-count"], headers["x-result-count"]) == ("5", "2")
    assert [s["name"] for s in body] == ["spec 1", "spec 2"]  # created_at, id ordering
    assert api.call("GET", SPECS, query="offset=10")[1] == []


def _names(api: Api, query: str) -> list[str]:
    return [s["name"] for s in api.call("GET", SPECS, query=query)[1]]


def test_collection_is_filterable_by_role_state_name_and_family(api: Api) -> None:
    a = create(api, name="A", familyName="Fam A")
    create(api, name="B", familyName="Fam B", serviceRole="RFS")
    promote(api, a["id"], "test")
    assert _names(api, "serviceRole=RFS") == ["B"] and _names(
        api, "lifecycleStatus=test"
    ) == ["A"]
    assert _names(api, "name=B") == ["B"] and _names(api, "familyName=Fam%20A") == ["A"]
    assert _names(api, "serviceRole=RFS&lifecycleStatus=test") == []
    total = api.call("GET", SPECS, query="serviceRole=CFS")[2]["x-total-count"]
    assert total == "1"


@pytest.mark.parametrize(
    "query",
    [
        "lifecycleStatus=nope",
        "serviceRole=XFS",
        "name=",
        "familyName=",
        "lifecycleStatus=",
    ],
)
def test_invalid_filters_are_400(api: Api, query: str) -> None:
    status, body, _ = api.call("GET", SPECS, query=query)
    assert (status, body["reason"]) == (400, "InvalidInput")


# -- fields= ------------------------------------------------------------------------------------


def test_fields_selection_keeps_identity_and_required_members(api: Api) -> None:
    spec = create(
        api, description="d", characteristics=[{"name": "bw", "valueType": "integer"}]
    )
    _, body, _ = api.call("GET", f"{SPECS}/{spec['id']}", query="fields=description")
    assert set(body) == {
        "id",
        "href",
        "@type",
        "name",
        "lifecycleStatus",
        "serviceRole",
        "version",
        "familyName",
        "fulfillable",
        "description",
    }
    _, items, _ = api.call("GET", SPECS, query="fields=characteristics")
    assert "characteristics" in items[0] and "description" not in items[0]


@pytest.mark.parametrize(
    "fields",
    ["bogus", "characteristics.name", "name,characteristics.valueType", "id,,x", ""],
)
def test_unknown_nested_or_empty_fields_are_400(api: Api, fields: str) -> None:
    spec = create(api)
    for path in (SPECS, f"{SPECS}/{spec['id']}"):
        status, body, _ = api.call("GET", path, query=f"fields={fields}")
        assert (status, body["reason"]) == (400, "InvalidInput"), (path, fields)


def test_invalid_fields_on_a_patch_is_rejected_before_the_mutation(api: Api) -> None:
    spec = create(api, description="old")
    status, _, _ = patch(api, spec["id"], {"description": "new"}, query="fields=nope")
    assert status == 400
    assert api.call("GET", f"{SPECS}/{spec['id']}")[1]["description"] == "old"


# -- item: get / patch / delete ----------------------------------------------------------------------


def test_get_unknown_specification_is_404(api: Api) -> None:
    status, body, _ = api.call("GET", f"{SPECS}/{uuid.uuid4()}")
    assert (status, body["reason"]) == (404, "NotFound")


def test_patch_merge_changes_only_the_given_member(api: Api) -> None:
    spec = create(api, description="old")
    status, body, _ = patch(api, spec["id"], {"description": "new"})
    assert (
        status == 200 and body["description"] == "new" and body["name"] == spec["name"]
    )


@pytest.mark.parametrize(
    "state_path", [(), ("test",), ("test", "active"), ("test", "active", "retired")]
)
@pytest.mark.parametrize(
    "patch_body",
    [
        {"serviceRole": "RFS"},
        {"id": "x"},
        {"version": 9},
        {"familyName": "f"},
        {"fulfillable": True},
    ],
)
def test_patching_an_immutable_field_is_400_in_every_state(
    api: Api, state_path: tuple[str, ...], patch_body: dict[str, Any]
) -> None:
    spec = create(api)
    promote(api, spec["id"], *state_path)
    status, body, _ = patch(api, spec["id"], patch_body)
    assert (status, body["reason"]) == (400, "InvalidInput")


def test_lifecycle_transitions_over_http(api: Api) -> None:
    spec = create(api)
    promote(api, spec["id"], "test", "active")
    assert [e[3] for e in api.sink.events] == ["test", "active"]
    status, body, _ = patch(api, spec["id"], {"lifecycleStatus": "draft"})
    assert (status, body["reason"]) == (
        409,
        "StateConflict",
    ) and "active → draft" in body["message"]
    status, body, _ = patch(api, spec["id"], {"name": "renamed"})
    assert status == 409 and "new draft version" in body["message"]
    promote(api, spec["id"], "retired")
    assert patch(api, spec["id"], {"lifecycleStatus": "active"})[0] == 409


def test_delete_returns_204_then_404_and_guards_hold(api: Api) -> None:
    spec = create(api)
    status, body, _ = api.call("DELETE", f"{SPECS}/{spec['id']}")
    assert (status, body) == (204, None)
    assert api.call("GET", f"{SPECS}/{spec['id']}")[0] == 404
    active = create(api)
    promote(api, active["id"], "test", "active")
    status, body, _ = api.call("DELETE", f"{SPECS}/{active['id']}")
    assert (status, body["reason"]) == (409, "StateConflict")


def test_idempotent_patch_replays_without_a_second_transition(api: Api) -> None:
    spec = create(api)
    first = api.call(
        "PATCH",
        f"{SPECS}/{spec['id']}",
        {"lifecycleStatus": "test"},
        headers={"Idempotency-Key": "p1"},
    )
    again = api.call(
        "PATCH",
        f"{SPECS}/{spec['id']}",
        {"lifecycleStatus": "test"},
        headers={"Idempotency-Key": "p1"},
    )
    assert (
        first[0] == again[0] == 200
        and first[1] == again[1]
        and len(api.sink.events) == 1
    )


# -- fulfillmentPatternRef ----------------------------------------------------------------------------------


def _published(api: Api, spec_id: str, status: str = "published") -> str:
    pattern = api.store.create_pattern(None, spec_id=spec_id, name=None, description=None, dsl_version="1.0",
                                       step_count=1, content={}, content_sha256="a" * 64)  # fmt: skip
    api.store.patterns[pattern["id"]]["lifecycle_status"] = status
    return str(pattern["id"])


def test_attach_and_detach_a_published_pattern(api: Api) -> None:
    spec = create(api)
    promote(api, spec["id"], "test", "active")
    pid = _published(api, spec["id"])
    events = len(api.sink.events)
    status, body, _ = api.call(
        "PUT", f"{SPECS}/{spec['id']}/fulfillmentPatternRef", {"id": pid}
    )
    assert status == 200 and body["fulfillable"] is True
    assert body["fulfillmentPatternRef"] == {
        "id": pid,
        "href": f"{BASE}/fulfillmentPattern/{pid}",
        "@type": "FulfillmentPatternRef",
    }
    assert len(api.sink.events) == events  # no event for a pointer update
    status, body, _ = api.call("DELETE", f"{SPECS}/{spec['id']}/fulfillmentPatternRef")
    assert (
        status == 200
        and body["fulfillable"] is False
        and "fulfillmentPatternRef" not in body
    )


@pytest.mark.parametrize(
    ("body", "status_code", "reason"),
    [
        ({"id": "x"}, 400, "UnknownReference"),
        ({}, 400, "InvalidInput"),
        ({"id": "x", "extra": 1}, 400, "InvalidInput"),
    ],
)
def test_attach_validates_the_body(
    api: Api, body: dict[str, Any], status_code: int, reason: str
) -> None:
    spec = create(api)
    promote(api, spec["id"], "test", "active")
    status, err, _ = api.call(
        "PUT", f"{SPECS}/{spec['id']}/fulfillmentPatternRef", body
    )
    assert (status, err["reason"]) == (status_code, reason)


def test_attach_rejections_over_http(api: Api) -> None:
    spec = create(api)
    draft_pattern = _published(api, spec["id"], "draft")
    assert (
        api.call(
            "PUT", f"{SPECS}/{spec['id']}/fulfillmentPatternRef", {"id": draft_pattern}
        )[2]
        is not None
    )
    status, err, _ = api.call(
        "PUT", f"{SPECS}/{spec['id']}/fulfillmentPatternRef", {"id": draft_pattern}
    )
    assert (status, err["reason"]) == (400, "InvalidPatternReference")
    promote(api, spec["id"], "test")
    pid = _published(api, spec["id"])
    status, err, _ = api.call(
        "PUT", f"{SPECS}/{spec['id']}/fulfillmentPatternRef", {"id": pid}
    )
    assert (status, err["reason"]) == (409, "StateConflict")  # spec not active
