"""fulfillmentPattern handlers through the router (task 4.3)."""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest
from conftest import BASE, Api

from service_catalog import deps
from service_catalog.seed import ACT1_PATTERN

PATTERNS = "fulfillmentPattern"
SAMPLE = {
    "sampleOrderItem": {
        "productSpecificationVersionId": str(uuid.uuid4()),
        "characteristics": {"bandwidthMbps": 100},
        "sites": [{"id": "A"}, {"id": "B"}, {"id": "C"}],
    }
}


def step(step_id: str = "a", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id, "kind": "callSystem", "system": "oso", "operation": "doIt",
        "completionMode": "callback", "dependsOn": [], "timeout": "P1D", "ponr": False,
        "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
    }  # fmt: skip
    return {**base, **kw}


def make_spec(api: Api) -> str:
    status, body, _ = api.call(
        "POST",
        "serviceSpecification",
        {"name": "svc", "serviceRole": "CFS"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 201
    return str(body["id"])


def create(
    api: Api, spec_id: str | None = None, key: str | None = None, **kw: Any
) -> dict[str, Any]:
    body = {
        "serviceSpecification": {"id": spec_id or make_spec(api)},
        "steps": [step()],
        **kw,
    }
    status, out, _ = api.call(
        "POST", PATTERNS, body, headers={"Idempotency-Key": key or str(uuid.uuid4())}
    )
    assert status == 201, out
    return out  # type: ignore[no-any-return]


def patch(
    api: Api, pid: str, body: dict[str, Any], query: str = ""
) -> tuple[int, Any, dict[str, str]]:
    return api.call("PATCH", f"{PATTERNS}/{pid}", body, query=query)


def dry_run(api: Api, pid: str, body: Any = None) -> tuple[int, Any, dict[str, str]]:
    return api.call("POST", f"{PATTERNS}/{pid}/dryRun", body or SAMPLE)


# -- create ------------------------------------------------------------------------------------------


def test_create_returns_201_with_identity_etag_and_references(api: Api) -> None:
    sid = make_spec(api)
    status, body, headers = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": sid}, "name": "v1", "steps": [step()]},
        headers={"Idempotency-Key": "c1"},
    )
    assert status == 201
    assert (
        body["href"] == f"{BASE}/fulfillmentPattern/{body['id']}" == headers["location"]
    )
    assert (
        body["@type"] == "FulfillmentPattern"
        and body["lifecycleStatus"] == "draft"
        and body["version"] == 1
    )
    assert body["serviceSpecification"] == {
        "id": sid,
        "href": f"{BASE}/serviceSpecification/{sid}",
        "@type": "ServiceSpecificationRef",
    }
    assert body["dryRunValidated"] is False and body["stepCount"] == 1
    assert headers["etag"] == f'W/"{body["contentSha256"][:16]}-draft"'


def test_create_requires_an_idempotency_key(api: Api) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": make_spec(api)}, "steps": [step()]},
    )
    assert (status, body["reason"]) == (400, "MissingIdempotencyKey")


def test_resubmission_with_the_same_key_returns_the_original_result(api: Api) -> None:
    sid = make_spec(api)
    first = create(api, sid, key="same")
    status, second, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": sid}, "steps": [step()]},
        headers={"Idempotency-Key": "same"},
    )
    assert status == 201 and second == first and len(api.store.patterns) == 1


def test_different_keys_create_separate_versions(api: Api) -> None:
    sid = make_spec(api)
    a, b = create(api, sid, key="k1"), create(api, sid, key="k2")
    assert a["id"] != b["id"] and (a["version"], b["version"]) == (1, 2)


def test_a_broken_version_returns_a_phase_ordered_error_body(api: Api) -> None:
    bad = [step("a", dependsOn=["b"]), step("b", dependsOn=["a"])]
    del bad[0]["retryPolicy"]
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": make_spec(api)}, "steps": bad},
        headers={"Idempotency-Key": "bad"},
    )
    assert (
        status == 400 and body["code"] == "400" and body["reason"] == "InvalidPattern"
    )
    assert body["@type"] == "PatternValidationError" and body["status"] == "400"
    assert body["message"] == body["errors"][0]["message"]
    assert (
        body["errors"][0]["code"] == "MissingRetryPolicy"
    )  # phase 3 reported; the phase-5 cycle is not
    assert (body["errors"][0]["stepId"], body["errors"][0]["field"]) == (
        "a",
        "retryPolicy",
    )
    assert api.store.patterns == {}


def test_cycle_error_names_the_cycle_path(api: Api) -> None:
    cyc = [step("a", dependsOn=["b"]), step("b", dependsOn=["a"])]
    _, body, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": make_spec(api)}, "steps": cyc},
        headers={"Idempotency-Key": "cyc"},
    )
    assert (
        body["errors"][0]["code"] == "CyclicDependency"
        and "a -> b -> a" in body["errors"][0]["message"]
    )


def test_an_invalid_pattern_does_not_consume_its_idempotency_key(api: Api) -> None:
    sid = make_spec(api)
    first = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": sid}, "steps": [step(system="ghost")]},
        headers={"Idempotency-Key": "fix-me"},
    )
    assert first[0] == 400
    fixed = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": sid}, "steps": [step()]},
        headers={"Idempotency-Key": "fix-me"},
    )
    assert fixed[0] == 201


@pytest.mark.parametrize(
    "body",
    [{"steps": [step()]}, {"serviceSpecification": {"id": "x"}, "steps": [step()]},
     {"serviceSpecification": {"id": str(uuid.uuid4())}}, {"serviceSpecification": {"id": str(uuid.uuid4())}, "steps": [step()], "lifecycleStatus": "published"}],
)  # fmt: skip
def test_invalid_create_bodies_are_400(api: Api, body: dict[str, Any]) -> None:
    status, err, _ = api.call("POST", PATTERNS, body, headers={"Idempotency-Key": "x"})
    assert (
        status == 400
        and err["reason"] in {"InvalidInput", "UnknownReference"}
        and api.store.patterns == {}
    )


def test_copy_from_over_http(api: Api) -> None:
    source = create(api, steps=copy.deepcopy(ACT1_PATTERN["steps"]))
    target = make_spec(api)
    status, copied, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": target}, "copyFrom": {"id": source["id"]}},
        headers={"Idempotency-Key": "cp"},
    )
    assert (
        status == 201
        and copied["steps"] == source["steps"]
        and copied["lifecycleStatus"] == "draft"
    )
    status, err, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": target}, "copyFrom": {"id": str(uuid.uuid4())}},
        headers={"Idempotency-Key": "cp2"},
    )
    assert (status, err["reason"]) == (400, "UnknownReference")


# -- reads --------------------------------------------------------------------------------------------


def test_get_returns_steps_with_compensation_and_an_etag(api: Api) -> None:
    pattern = create(api, steps=copy.deepcopy(ACT1_PATTERN["steps"]))
    status, body, headers = api.call("GET", f"{PATTERNS}/{pattern['id']}")
    assert status == 200 and headers["etag"].startswith('W/"')
    design = next(s for s in body["steps"] if s["id"] == "design")
    assert design["compensatedBy"] == "cancel-design" and design["ponr"] is False
    assert next(s for s in body["steps"] if s["id"] == "go-live")["ponr"] is True
    status, projected, _ = api.call(
        "GET", f"{PATTERNS}/{pattern['id']}", query="fields=name"
    )
    assert (
        status == 200
        and "steps" not in projected
        and "dryRunValidated" not in projected
    )


def test_list_excludes_steps_unless_selected_and_reports_totals(api: Api) -> None:
    sid = make_spec(api)
    for _ in range(3):
        create(api, sid)
    status, items, headers = api.call("GET", PATTERNS, query="limit=2")
    assert (
        status == 200
        and len(items) == 2
        and headers["x-total-count"] == "3"
        and headers["x-result-count"] == "2"
    )
    assert all("steps" not in i and i["serviceSpecification"]["href"] for i in items)
    assert all("steps" in i for i in api.call("GET", PATTERNS, query="fields=steps")[1])
    assert (
        api.call(
            "GET", PATTERNS, query=f"serviceSpecificationId={sid}&lifecycleStatus=draft"
        )[2]["x-total-count"]
        == "3"
    )
    assert (
        api.call("GET", PATTERNS, query="lifecycleStatus=published")[2]["x-total-count"]
        == "0"
    )


@pytest.mark.parametrize(
    "query",
    [
        "fields=bogus",
        "fields=steps.id",
        "lifecycleStatus=",
        "serviceSpecificationId=",
        "lifecycleStatus=x",
        "serviceSpecificationId=nope",
    ],
)
def test_invalid_list_parameters_are_400(api: Api, query: str) -> None:
    assert api.call("GET", PATTERNS, query=query)[0] == 400


# -- lifecycle ---------------------------------------------------------------------------------------------------


def test_publication_gate_over_http(api: Api) -> None:
    pattern = create(api)
    assert patch(api, pattern["id"], {"lifecycleStatus": "test"})[0] == 200
    status, err, _ = patch(api, pattern["id"], {"lifecycleStatus": "published"})
    assert (status, err["reason"]) == (409, "DryRunRequired")
    assert dry_run(api, pattern["id"])[0] == 200
    status, body, headers = patch(api, pattern["id"], {"lifecycleStatus": "published"})
    assert (
        status == 200
        and body["lifecycleStatus"] == "published"
        and body["dryRunValidated"] is True
    )
    assert headers["etag"].endswith('-published"')
    assert [e[3] for e in api.sink.events if e[0] == "pattern"] == ["test", "published"]


def test_edit_invalidates_the_dry_run_and_patch_validates_fields_first(
    api: Api,
) -> None:
    pattern = create(api)
    patch(api, pattern["id"], {"lifecycleStatus": "test"})
    dry_run(api, pattern["id"])
    status, edited, _ = patch(
        api, pattern["id"], {"steps": [step(), step("b", dependsOn=["a"])]}
    )
    assert (
        status == 200
        and edited["dryRunValidated"] is False
        and edited["stepCount"] == 2
    )
    assert patch(api, pattern["id"], {"name": "zzz"}, query="fields=bogus")[0] == 400
    assert api.call("GET", f"{PATTERNS}/{pattern['id']}")[1].get("name") != "zzz"


def test_invalid_transitions_and_immutability_are_409(api: Api) -> None:
    pattern = create(api)
    for target in ("published", "retired", "draft"):
        status, err, _ = patch(api, pattern["id"], {"lifecycleStatus": target})
        assert (status, err["reason"]) == (409, "StateConflict"), target
    patch(api, pattern["id"], {"lifecycleStatus": "test"})
    dry_run(api, pattern["id"])
    patch(api, pattern["id"], {"lifecycleStatus": "published"})
    status, err, _ = patch(api, pattern["id"], {"steps": [step("z")]})
    assert (status, err["reason"]) == (409, "StateConflict") and "new version" in err[
        "message"
    ]


def test_invalid_patch_bodies_are_400(api: Api) -> None:
    pattern = create(api)
    for body in (
        {"version": 2},
        {"serviceSpecification": {"id": "x"}},
        {"lifecycleStatus": "bogus"},
        {"name": None},
        {"steps": "no"},
    ):
        status, err, _ = patch(api, pattern["id"], body)
        assert status == 400 and err["reason"] in {"InvalidInput", "InvalidPattern"}, (
            body
        )


def test_delete_rules(api: Api) -> None:
    pattern = create(api)
    status, body, _ = api.call("DELETE", f"{PATTERNS}/{pattern['id']}")
    assert (status, body) == (204, None) and api.call(
        "GET", f"{PATTERNS}/{pattern['id']}"
    )[0] == 404
    published = create(api)
    patch(api, published["id"], {"lifecycleStatus": "test"})
    dry_run(api, published["id"])
    patch(api, published["id"], {"lifecycleStatus": "published"})
    assert api.call("DELETE", f"{PATTERNS}/{published['id']}")[0] == 409
    assert api.call("GET", f"{PATTERNS}/{uuid.uuid4()}")[0] == 404


# -- dry run ----------------------------------------------------------------------------------------------------------


def test_dry_run_returns_the_plan_preview_and_dry_run_validated(api: Api) -> None:
    pattern = create(api, steps=copy.deepcopy(ACT1_PATTERN["steps"]))
    status, body, _ = dry_run(api, pattern["id"])
    assert status == 200 and body["dryRunValidated"] is True and body["itemCount"] == 12
    assert (
        body["patternVersionId"] == pattern["id"] and len(body["contentSha256"]) == 64
    )
    go_live = next(i for i in body["items"] if i["itemId"] == "go-live")
    assert (go_live["ponr"], go_live["timeout"], go_live["jeopardyAfter"]) == (
        True,
        "P5D",
        "P4D",
    )
    assert api.call("GET", f"{PATTERNS}/{pattern['id']}")[1]["dryRunValidated"] is True
    assert [
        e for e in api.sink.events if e[0] == "pattern"
    ] == []  # a dry run publishes nothing


def test_dry_run_with_an_empty_site_list_is_400_and_records_nothing(api: Api) -> None:
    pattern = create(api, steps=copy.deepcopy(ACT1_PATTERN["steps"]))
    bad = {"sampleOrderItem": {**SAMPLE["sampleOrderItem"], "sites": []}}
    status, err, _ = dry_run(api, pattern["id"], bad)
    assert (status, err["reason"]) == (
        400,
        "InvalidSample",
    ) and api.store.dry_runs == set()
    assert dry_run(api, str(uuid.uuid4()))[0] == 404


def test_dry_run_of_a_published_version_is_409_per_contract_or_allowed_by_service(
    api: Api,
) -> None:
    pattern = create(api)
    patch(api, pattern["id"], {"lifecycleStatus": "test"})
    dry_run(api, pattern["id"])
    patch(api, pattern["id"], {"lifecycleStatus": "published"})
    for state in ("published", "retired"):
        status, err, _ = dry_run(api, pattern["id"])
        assert (status, err["reason"]) == (409, "StateConflict"), state
        patch(api, pattern["id"], {"lifecycleStatus": "retired"})


# -- capability-target call steps (add-capability-registry, task 1.5) ------------------------


def capability_step(step_id: str = "activate", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id, "kind": "callSystem", "capability": "activateService",
        "dependsOn": [], "timeout": "P10D", "jeopardyAfter": "P7D", "ponr": True,
        "retryPolicy": {"maxAttempts": 5, "initialInterval": "PT30S",
                        "backoffCoefficient": 2, "maxInterval": "PT15M"},
    }  # fmt: skip
    return {**base, **kw}


def test_create_capability_target_pattern_returns_201_with_dsl_version_1_0(
    api: Api,
) -> None:
    sid = make_spec(api)
    status, body, headers = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": sid},
            "steps": [
                capability_step(mappingId="map-activate", parameters={"region": "US"})
            ],
        },
        headers={"Idempotency-Key": "cap-store"},
    )
    assert status == 201 and body["dslVersion"] == "1.0"
    assert body["@type"] == "FulfillmentPattern"
    assert body["lifecycleStatus"] == "draft" and body["stepCount"] == 1
    assert body["href"] == headers["location"]
    assert headers["etag"] == f'W/"{body["contentSha256"][:16]}-draft"'
    activate = body["steps"][0]
    assert (activate["kind"], activate["capability"]) == (
        "callSystem",
        "activateService",
    )
    assert activate["mappingId"] == "map-activate"
    assert activate["parameters"] == {"region": "US"}
    assert (activate["timeout"], activate["jeopardyAfter"], activate["ponr"]) == (
        "P10D",
        "P7D",
        True,
    )
    assert activate["retryPolicy"]["maxAttempts"] == 5
    for absent in ("system", "operation", "completionMode", "pollInterval"):
        assert absent not in activate
    status, read, _ = api.call("GET", f"{PATTERNS}/{body['id']}")
    assert status == 200 and read["dslVersion"] == "1.0"
    assert read["steps"] == body["steps"]


@pytest.mark.parametrize("capability", ["ActivateService", "activate_service"])
def test_invalid_capability_name_is_400_naming_step_and_capability(
    api: Api, capability: str
) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "steps": [capability_step(capability=capability)],
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert body["code"] == "400" and body["status"] == "400"
    assert body["@type"] == "PatternValidationError"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("InvalidStep", "activate", "capability")
    ]
    assert "activate" in body["message"] and "capability" in body["message"]
    assert api.store.patterns == {}


@pytest.mark.parametrize(
    "field", ("capability", "system", "operation", "completionMode", "pollInterval")
)
def test_explicit_null_target_field_is_400_at_save(api: Api, field: str) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "steps": [capability_step(**{field: None})],
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert body["code"] == "400" and body["status"] == "400"
    assert body["@type"] == "PatternValidationError"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("InvalidStep", "activate", field)
    ]
    assert "activate" in body["message"] and field in body["message"]
    assert api.store.patterns == {}


def test_null_capability_alongside_system_target_is_400_not_conflict(api: Api) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "steps": [
                capability_step(
                    capability=None,
                    system="oso",
                    operation="doIt",
                    completionMode="callback",
                )
            ],
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("InvalidStep", "activate", "capability")
    ]
    assert "ConflictingTarget" not in [e["code"] for e in body["errors"]]
    assert api.store.patterns == {}


def test_capability_alongside_system_operation_or_completion_mode_is_400(
    api: Api,
) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "steps": [step("activate", capability="activateService")],
        },
        headers={"Idempotency-Key": "both-forms"},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("ConflictingTarget", "activate", "system"),
        ("ConflictingTarget", "activate", "operation"),
        ("ConflictingTarget", "activate", "completionMode"),
    ]
    assert "activate" in body["message"]
    assert api.store.patterns == {}


def test_capability_alongside_only_system_or_poll_interval_is_400(
    api: Api,
) -> None:
    sid = make_spec(api)
    only_system = capability_step()
    only_system["system"] = "oso"
    only_poll = capability_step(pollInterval="PT30S")
    neither = capability_step()
    del neither["capability"]
    cases: list[tuple[dict[str, Any], list[str], str]] = [
        (only_system, ["system"], "ConflictingTarget"),
        (only_poll, ["pollInterval"], "ConflictingTarget"),
        (neither, ["system", "operation", "completionMode"], "MissingField"),
    ]
    for bad, fields, code in cases:
        status, body, _ = api.call(
            "POST",
            PATTERNS,
            {"serviceSpecification": {"id": sid}, "steps": [bad]},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert status == 400 and body["reason"] == "InvalidPattern", fields
        assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
            (code, "activate", f) for f in fields
        ]
    assert api.store.patterns == {}


def test_call_step_without_operation_is_400_naming_step_and_operation(
    api: Api,
) -> None:
    bad = step("activate")
    del bad["operation"]
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {"serviceSpecification": {"id": make_spec(api)}, "steps": [bad]},
        headers={"Idempotency-Key": "no-operation"},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("MissingField", "activate", "operation")
    ]
    assert "activate" in body["message"] and "operation" in body["message"]
    assert api.store.patterns == {}


def test_unknown_system_validation_applies_only_to_the_system_target_form(
    api: Api,
) -> None:
    sid = make_spec(api)
    stored = create(api, sid, steps=[capability_step()])
    assert stored["steps"][0]["capability"] == "activateService"
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": sid},
            "steps": [step("activate", system="nosuchsystem")],
        },
        headers={"Idempotency-Key": "unknown-system"},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert [(e["code"], e["stepId"], e["field"]) for e in body["errors"]] == [
        ("UnknownSystem", "activate", "system")
    ]
    assert "nosuchsystem" in body["message"] and "activate" in body["message"]
    assert len(api.store.patterns) == 1


def test_unregistered_capability_is_accepted_at_save_test_dry_run_and_publish(
    api: Api,
) -> None:
    pattern = create(
        api,
        key="unregistered-cap",
        steps=[capability_step(capability="teleportCustomer")],
    )
    assert pattern["lifecycleStatus"] == "draft"
    pid = pattern["id"]
    assert patch(api, pid, {"lifecycleStatus": "test"})[0] == 200
    status, preview, _ = dry_run(api, pid)
    assert status == 200 and preview["items"][0]["capability"] == "teleportCustomer"
    status, published, _ = patch(api, pid, {"lifecycleStatus": "published"})
    assert status == 200 and published["lifecycleStatus"] == "published"
    assert published["steps"][0]["capability"] == "teleportCustomer"
    assert [e[3] for e in api.sink.events if e[0] == "pattern"] == ["test", "published"]


def test_save_and_dry_run_make_no_hub_call(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def no_network(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        raise AssertionError("integration-hub contacted")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("socket.create_connection", no_network)
    monkeypatch.setattr(deps, "get_publisher", lambda: no_network())
    monkeypatch.setattr(deps, "get_catalog", lambda: no_network())
    monkeypatch.setenv("GALAXY_HUB_PUBLISH_URL", "http://127.0.0.1:9/hub")
    monkeypatch.setenv("GALAXY_HUB_URL", "http://127.0.0.1:9/hub")
    monkeypatch.setenv("GALAXY_PRODUCT_CATALOG_URL", "http://127.0.0.1:9/catalog")
    status, created, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "steps": [capability_step()],
        },
        headers={"Idempotency-Key": "no-hub"},
    )
    assert status == 201 and created["steps"][0]["capability"] == "activateService"
    before_events = list(api.sink.events)
    status, preview, _ = dry_run(api, created["id"])
    assert status == 200 and preview["items"][0]["capability"] == "activateService"
    assert api.sink.events == before_events and attempts == []
    assert api.store.dry_runs


def test_dsl_version_1_1_is_rejected_400_naming_dsl_version(api: Api) -> None:
    status, body, _ = api.call(
        "POST",
        PATTERNS,
        {
            "serviceSpecification": {"id": make_spec(api)},
            "dslVersion": "1.1",
            "steps": [capability_step()],
        },
        headers={"Idempotency-Key": "dsl-1-1"},
    )
    assert status == 400 and body["reason"] == "InvalidPattern"
    assert body["code"] == "400" and body["status"] == "400"
    assert [(e["code"], e["field"]) for e in body["errors"]] == [
        ("UnsupportedDslVersion", "dslVersion")
    ]
    assert "dslVersion" in body["message"]
    assert api.store.patterns == {}


def test_system_targeted_pattern_reads_and_dry_runs_unchanged(api: Api) -> None:
    pattern = create(api, steps=copy.deepcopy(ACT1_PATTERN["steps"]))
    pid = pattern["id"]
    assert pattern["dslVersion"] == "1.0"
    patch(api, pid, {"lifecycleStatus": "test"})
    status, preview, _ = dry_run(api, pid)
    assert status == 200
    design = next(i for i in preview["items"] if i["itemId"] == "design")
    assert (design["system"], design["operation"], design["completionMode"]) == (
        "oso",
        "createDesign",
        "callback",
    )
    assert all("capability" not in i for i in preview["items"])
    status, published, _ = patch(api, pid, {"lifecycleStatus": "published"})
    assert status == 200 and published["dslVersion"] == "1.0"
    status, read, _ = api.call("GET", f"{PATTERNS}/{pid}")
    assert status == 200
    assert read["steps"] == pattern["steps"] == published["steps"]
    assert all("capability" not in s for s in read["steps"])


def test_dry_run_previews_capability_target_unresolved_even_with_a_matching_rule(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def no_network(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        raise AssertionError("integration-hub contacted")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("socket.create_connection", no_network)
    monkeypatch.setattr(deps, "get_publisher", lambda: no_network())
    monkeypatch.setattr(deps, "get_catalog", lambda: no_network())
    # An effective routing rule for activateService exists in the hub; the dry
    # run must stay pure and never read it. Hub seams are poisoned so any lookup
    # would fail the test.
    prepare = step(
        "prepare", system="oso", operation="createDesign", completionMode="callback"
    )
    activate = capability_step()
    activate["dependsOn"] = ["prepare"]
    pattern = create(api, steps=[prepare, activate])
    pid = pattern["id"]
    patch(api, pid, {"lifecycleStatus": "test"})
    before_events = list(api.sink.events)
    status, preview, _ = dry_run(api, pid)
    assert status == 200 and preview["dryRunValidated"] is True
    item = next(i for i in preview["items"] if i["itemId"] == "activate")
    assert item["capability"] == "activateService"
    assert list(item["dependsOn"]) == ["prepare"]
    assert (item["ponr"], item["timeout"], item["jeopardyAfter"]) == (
        True,
        "P10D",
        "P7D",
    )
    for absent in (
        "adapterId",
        "routingRuleId",
        "systemId",
        "system",
        "operation",
        "completionMode",
        "pollInterval",
    ):
        assert absent not in item
    assert api.sink.events == before_events and attempts == []
