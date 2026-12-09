"""decompositionRule and decompositionEvaluation handlers through the router (task 4.4)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import BASE, Api
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_catalog_principals import M2M, PM
from test_rules import FakeCatalog

from service_catalog import deps

RULES = "decompositionRule"
PSV = str(uuid.uuid4())
TOKEN = "Bearer SENTINEL-TOKEN-api-4d1f"


@pytest.fixture
def catalog(api: Api) -> FakeCatalog:
    fake = FakeCatalog()
    fake.put(spec_id=PSV)
    deps.set_catalog(fake)
    return fake


def make_spec(api: Api, role: str = "CFS") -> str:
    status, body, _ = api.call("POST", "serviceSpecification", {"name": f"svc-{uuid.uuid4().hex[:6]}", "serviceRole": role,
                               "characteristics": [{"name": "bandwidth", "valueType": "integer"}]}, headers={"Idempotency-Key": str(uuid.uuid4())})  # fmt: skip
    assert status == 201
    sid = str(body["id"])
    for state in ("test", "active"):
        assert (
            api.call(
                "PATCH", f"serviceSpecification/{sid}", {"lifecycleStatus": state}
            )[0]
            == 200
        )
    return sid


def target(spec_id: str, **kw: Any) -> dict[str, Any]:
    return {
        "serviceSpecificationId": spec_id,
        "serviceRole": "CFS",
        "multiplicity": "perItem",
        **kw,
    }


def create(
    api: Api, *, spec: str | None = None, key: str | None = None, **kw: Any
) -> dict[str, Any]:
    body = {
        "productSpecificationVersionId": PSV,
        "targets": [target(spec or make_spec(api))],
        **kw,
    }
    status, out, _ = api.call(
        "POST",
        RULES,
        body,
        headers={"Idempotency-Key": key or str(uuid.uuid4()), "Authorization": TOKEN},
    )
    assert status == 201, out
    return out  # type: ignore[no-any-return]


def patch(api: Api, rid: str, body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
    return api.call("PATCH", f"{RULES}/{rid}", body, headers={"Authorization": TOKEN})


# -- create / read -------------------------------------------------------------------------------


def test_create_returns_201_location_and_forwards_the_callers_token(
    api: Api, catalog: FakeCatalog
) -> None:
    cond = [
        {
            "characteristic": "bandwidthMbps",
            "op": "between",
            "value": {"min": 100, "max": 1000},
        }
    ]
    status, body, headers = api.call("POST", RULES, {"productSpecificationVersionId": PSV, "condition": cond, "targets": [target(make_spec(api))]},
                                     headers={"Idempotency-Key": "r1", "Authorization": TOKEN, "X-Correlation-Id": "corr-7"})  # fmt: skip
    assert (
        status == 201
        and body["lifecycleStatus"] == "draft"
        and body["versionNumber"] == 1
    )
    assert (
        body["href"] == f"{BASE}/decompositionRule/{body['id']}" == headers["location"]
        and body["@type"] == "DecompositionRule"
    )
    assert body["condition"] == cond and body["conditionVersion"] == "1"
    assert catalog.calls == [
        (PSV, TOKEN, "corr-7")
    ]  # token + correlation id forwarded verbatim
    assert TOKEN not in json.dumps(body)


def test_create_requires_an_idempotency_key_and_replays_idempotently(
    api: Api, catalog: FakeCatalog
) -> None:
    spec = make_spec(api)
    body = {"productSpecificationVersionId": PSV, "targets": [target(spec)]}
    assert (
        api.call("POST", RULES, body, headers={"Authorization": TOKEN})[1]["reason"]
        == "MissingIdempotencyKey"
    )
    first = api.call(
        "POST", RULES, body, headers={"Idempotency-Key": "same", "Authorization": TOKEN}
    )
    again = api.call(
        "POST", RULES, body, headers={"Idempotency-Key": "same", "Authorization": TOKEN}
    )
    assert (
        first[0] == again[0] == 201
        and first[1] == again[1]
        and len(api.store.rules) == 1
    )
    other = api.call(
        "POST",
        RULES,
        body,
        headers={"Idempotency-Key": "other", "Authorization": TOKEN},
    )
    assert other[1]["versionNumber"] == 2


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda b: b.update(productSpecificationVersionId="ps-does-not-exist"), "UnknownReference"),
        (lambda b: b.update(targets=[]), "InvalidInput"),
        (lambda b: b.update(lifecycleStatus="active"), "InvalidInput"),
        (lambda b: b.update(condition=[{"characteristic": "colour", "op": "eq", "value": "red"}]), "InvalidCondition"),
    ],
)  # fmt: skip
def test_invalid_create_payloads(
    api: Api, catalog: FakeCatalog, mutate: Any, reason: str
) -> None:
    body: dict[str, Any] = {
        "productSpecificationVersionId": PSV,
        "targets": [target(make_spec(api))],
    }
    mutate(body)
    status, err, _ = api.call(
        "POST", RULES, body, headers={"Idempotency-Key": "x", "Authorization": TOKEN}
    )
    assert (status, err["reason"]) == (400, reason) and api.store.rules == []


def test_upstream_failure_is_503_without_leaking_the_token(
    api: Api, catalog: FakeCatalog
) -> None:
    catalog.fault = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="down",
    )
    status, err, headers = api.call("POST", RULES, {"productSpecificationVersionId": PSV, "targets": [target(make_spec(api))]},
                                    headers={"Idempotency-Key": "u", "Authorization": TOKEN})  # fmt: skip
    assert (status, err["reason"]) == (503, "UpstreamUnavailable")
    assert "SENTINEL" not in json.dumps(err) + json.dumps(headers)


def test_get_list_filter_and_totals(api: Api, catalog: FakeCatalog) -> None:
    spec = make_spec(api)
    a, b = create(api, spec=spec), create(api, spec=spec)
    patch(api, b["id"], {"lifecycleStatus": "active"})
    assert api.call("GET", f"{RULES}/{a['id']}")[1] == a
    status, items, headers = api.call(
        "GET", RULES, query=f"productSpecificationVersionId={PSV}&limit=1"
    )
    assert (
        status == 200
        and len(items) == 1
        and headers["x-total-count"] == "2"
        and headers["x-result-count"] == "1"
    )
    assert (
        api.call("GET", RULES, query="lifecycleStatus=active")[2]["x-total-count"]
        == "1"
    )
    _, projected, _ = api.call("GET", f"{RULES}/{a['id']}", query="fields=condition")
    assert (
        set(projected)
        >= {"id", "href", "@type", "targets", "lifecycleStatus", "condition"}
        and "createdAt" not in projected
    )
    for query in (
        "fields=targets.spec",
        "fields=bogus",
        "lifecycleStatus=",
        "productSpecificationVersionId=",
        "productSpecificationVersionId=zzz",
    ):
        assert api.call("GET", RULES, query=query)[0] == 400, query
    assert api.call("GET", f"{RULES}/{uuid.uuid4()}")[0] == 404


# -- patch / activate / retire / delete ---------------------------------------------------------------------


def test_activation_retires_the_predecessor_and_publishes_both_events(
    api: Api, catalog: FakeCatalog
) -> None:
    spec = make_spec(api)
    v1, v2 = create(api, spec=spec), create(api, spec=spec)
    assert (
        patch(api, v1["id"], {"lifecycleStatus": "active"})[1]["lifecycleStatus"]
        == "active"
    )
    api.sink.events.clear()
    status, body, _ = patch(api, v2["id"], {"lifecycleStatus": "active"})
    assert status == 200 and body["lifecycleStatus"] == "active"
    assert api.sink.events == [
        ("rule", v1["id"], "active", "retired"),
        ("rule", v2["id"], "draft", "active"),
    ]
    assert api.call("GET", f"{RULES}/{v1['id']}")[1]["lifecycleStatus"] == "retired"


def test_activation_needs_a_test_or_active_product_specification(
    api: Api, catalog: FakeCatalog
) -> None:
    rule = create(api)
    catalog.put(state="draft", spec_id=PSV)
    status, err, _ = patch(api, rule["id"], {"lifecycleStatus": "active"})
    assert (status, err["reason"]) == (400, "ReferenceNotActive")


def test_editing_an_active_rule_is_409_and_unchanged(
    api: Api, catalog: FakeCatalog
) -> None:
    rule = create(api)
    patch(api, rule["id"], {"lifecycleStatus": "active"})
    status, err, _ = patch(api, rule["id"], {"condition": []})
    assert (status, err["reason"]) == (
        409,
        "StateConflict",
    ) and "new version must be created" in err["message"]
    assert api.call("GET", f"{RULES}/{rule['id']}")[1]["condition"] == rule["condition"]


def test_draft_edit_retire_and_invalid_transitions(
    api: Api, catalog: FakeCatalog
) -> None:
    rule = create(api)
    cond = [{"characteristic": "tier", "op": "in", "value": ["gold"]}]
    assert patch(api, rule["id"], {"condition": cond})[1]["condition"] == cond
    for body in ({"lifecycleStatus": "retired"}, {"lifecycleStatus": "draft"}):
        assert patch(api, rule["id"], body)[0] in (400, 409)
    patch(api, rule["id"], {"lifecycleStatus": "active"})
    status, body, _ = patch(api, rule["id"], {"lifecycleStatus": "retired"})
    assert status == 200 and body["lifecycleStatus"] == "retired"
    assert patch(api, rule["id"], {"lifecycleStatus": "active"})[0] == 409


@pytest.mark.parametrize(
    "body",
    [
        {"productSpecificationVersionId": PSV},
        {"versionNumber": 2},
        {"lifecycleStatus": None},
        {"lifecycleStatus": "draft"},
    ],
)
def test_invalid_patch_bodies_are_400(
    api: Api, catalog: FakeCatalog, body: dict[str, Any]
) -> None:
    rule = create(api)
    status, err, _ = patch(api, rule["id"], body)
    assert (status, err["reason"]) == (400, "InvalidInput")


def test_delete_only_drafts(api: Api, catalog: FakeCatalog) -> None:
    a, b = create(api), create(api)
    patch(api, b["id"], {"lifecycleStatus": "active"})
    assert (
        api.call("DELETE", f"{RULES}/{a['id']}")[0] == 204
        and api.call("GET", f"{RULES}/{a['id']}")[0] == 404
    )
    status, err, _ = api.call("DELETE", f"{RULES}/{b['id']}")
    assert (status, err["reason"]) == (409, "StateConflict")


# -- evaluation ---------------------------------------------------------------------------------------------------


def evaluation_body(**kw: Any) -> dict[str, Any]:
    return {
        "productSpecificationVersionId": PSV,
        "characteristics": {"bandwidthMbps": 500},
        "sites": [{"id": "A"}, {"id": "B"}],
        **kw,
    }


def test_three_outcomes_are_all_200(api: Api, catalog: FakeCatalog) -> None:
    status, body, _ = api.call("POST", "decompositionEvaluation", evaluation_body())
    assert (status, body["outcome"], body["results"]) == (200, "NO_ACTIVE_RULE", [])
    rule = create(
        api, condition=[{"characteristic": "bandwidthMbps", "op": "eq", "value": 10}]
    )
    patch(api, rule["id"], {"lifecycleStatus": "active"})
    status, body, _ = api.call("POST", "decompositionEvaluation", evaluation_body())
    assert (status, body["outcome"], body["results"]) == (200, "NO_APPLICABLE_RULE", [])
    status, body, _ = api.call(
        "POST",
        "decompositionEvaluation",
        evaluation_body(characteristics={"bandwidthMbps": 10}),
    )
    assert status == 200 and body["outcome"] == "MATCHED"
    assert (body["ruleVersionId"], body["ruleVersionNumber"]) == (
        rule["id"],
        1,
    ) and len(body["results"]) == 1


def test_per_site_expansion_and_mapping_over_http(
    api: Api, catalog: FakeCatalog
) -> None:
    spec = make_spec(api)
    rule = create(
        api,
        spec=None,
        targets=[
            target(
                spec,
                multiplicity="perSite",
                characteristicMappings=[{"from": "bandwidthMbps", "to": "bandwidth"}],
            )
        ],
    )
    patch(api, rule["id"], {"lifecycleStatus": "active"})
    _, body, _ = api.call("POST", "decompositionEvaluation", evaluation_body())
    assert [(r["siteId"], r["characteristics"]) for r in body["results"]] == [
        ("A", {"bandwidth": 500}),
        ("B", {"bandwidth": 500}),
    ]


@pytest.mark.parametrize(
    "body",
    [
        evaluation_body(sites=[{"id": f"s{i}"} for i in range(101)]),
        evaluation_body(characteristics={"x": "y" * 257}),
        evaluation_body(characteristics={"bad name": 1}),
        evaluation_body(characteristics={f"c{i}": 1 for i in range(101)}),
        evaluation_body(sites=[{"id": "a"}, {"id": "a"}]),
        evaluation_body(extra=1),
        {"characteristics": {}},
        {"productSpecificationVersionId": "nope"},
    ],
)
def test_evaluation_bounds_are_400(api: Api, body: dict[str, Any]) -> None:
    status, err, _ = api.call("POST", "decompositionEvaluation", body)
    assert (status, err["reason"]) == (400, "InvalidInput")


@pytest.mark.parametrize("caller", [PM, M2M])
def test_a_pm_or_m2m_token_can_evaluate(
    api: Api, catalog: FakeCatalog, caller: Any
) -> None:
    api.as_caller(caller)
    assert api.call("POST", "decompositionEvaluation", evaluation_body())[0] == 200
    assert api.vp.calls == []
