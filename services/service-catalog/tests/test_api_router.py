"""Router, auth, authorization and error-model tests (task 4.1)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import BASE, Api, FakePolicyClient
from galaxy_common.testing import make_api_event
from service_catalog_principals import CATALOG_MANAGER, M2M, PM, SERVICE_DESIGNER

from service_catalog import (
    archetypes,
    audit,
    config,
    deps,
    events,
    modifiers,
    pattern_handlers,
    resolution,
    router,
    rule_handlers,
    spec_handlers,
)

SID = str(uuid.uuid4())


def _spy(name: str, called: list[str]) -> Any:
    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append(name)
        return {"statusCode": 200, "body": "{}", "headers": {}}

    return spy


ROUTES = [
    ("GET", "serviceSpecification", spec_handlers, "list_handler"),
    ("POST", "serviceSpecification", spec_handlers, "create_handler"),
    ("GET", f"serviceSpecification/{SID}", spec_handlers, "item_handler"),
    ("PATCH", f"serviceSpecification/{SID}", spec_handlers, "item_handler"),
    ("DELETE", f"serviceSpecification/{SID}", spec_handlers, "item_handler"),
    (
        "PUT",
        f"serviceSpecification/{SID}/fulfillmentPatternRef",
        spec_handlers,
        "pattern_ref_handler",
    ),
    (
        "DELETE",
        f"serviceSpecification/{SID}/fulfillmentPatternRef",
        spec_handlers,
        "pattern_ref_handler",
    ),
    ("GET", "fulfillmentPattern", pattern_handlers, "list_handler"),
    ("POST", "fulfillmentPattern", pattern_handlers, "create_handler"),
    ("GET", f"fulfillmentPattern/{SID}", pattern_handlers, "item_handler"),
    ("PATCH", f"fulfillmentPattern/{SID}", pattern_handlers, "item_handler"),
    ("DELETE", f"fulfillmentPattern/{SID}", pattern_handlers, "item_handler"),
    ("POST", f"fulfillmentPattern/{SID}/dryRun", pattern_handlers, "dry_run_handler"),
    ("GET", "decompositionRule", rule_handlers, "list_handler"),
    ("POST", "decompositionRule", rule_handlers, "create_handler"),
    ("GET", f"decompositionRule/{SID}", rule_handlers, "item_handler"),
    ("PATCH", f"decompositionRule/{SID}", rule_handlers, "item_handler"),
    ("DELETE", f"decompositionRule/{SID}", rule_handlers, "item_handler"),
    ("POST", "decompositionEvaluation", rule_handlers, "evaluation_handler"),
    ("GET", "archetype", archetypes, "list_handler"),
    ("POST", "archetype", archetypes, "create_handler"),
    ("GET", f"archetype/{SID}", archetypes, "item_handler"),
    ("PATCH", f"archetype/{SID}", archetypes, "item_handler"),
    ("GET", "modifier", modifiers, "list_handler"),
    ("POST", "modifier", modifiers, "create_handler"),
    ("GET", f"modifier/{SID}", modifiers, "item_handler"),
    ("PATCH", f"modifier/{SID}", modifiers, "item_handler"),
    ("GET", "archetypeResolution", resolution, "resolve_handler"),
]


@pytest.mark.parametrize(("method", "path", "module", "attribute"), ROUTES)
def test_every_route_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, module: Any, attribute: str
) -> None:
    called: list[str] = []
    monkeypatch.setattr(module, attribute, _spy(attribute, called))
    result = router.handler(make_api_event(method=method, path=f"{BASE}/{path}"), None)
    assert called == [attribute] and result["statusCode"] == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "unknownResource"),
        ("PUT", "serviceSpecification"),
        ("POST", f"serviceSpecification/{SID}"),
        ("GET", f"serviceSpecification/{SID}/fulfillmentPatternRef"),
        ("POST", f"serviceSpecification/{SID}/dryRun"),
        ("GET", f"fulfillmentPattern/{SID}/dryRun"),
        ("GET", f"fulfillmentPattern/{SID}/extra/more"),
        ("DELETE", "decompositionEvaluation"),
        ("PATCH", "decompositionRule"),
        # V-2 (threat-model T-3): no DELETE/PUT route exists for the registry
        # definitions and archetypeResolution is GET only.
        ("DELETE", f"archetype/{SID}"),
        ("PUT", f"archetype/{SID}"),
        ("DELETE", f"modifier/{SID}"),
        ("PUT", f"modifier/{SID}"),
        ("POST", "archetypeResolution"),
    ],
)
def test_unknown_route_is_a_tmf_404_carrying_the_correlation_id(
    api: Api, method: str, path: str
) -> None:
    status, body, headers = api.call(
        method, path, headers={"X-Correlation-Id": "corr-xyz"}
    )
    assert status == 404 and body["code"] == "404" and body["reason"] == "NotFound"
    assert headers["x-correlation-id"] == "corr-xyz"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", f"archetype/{SID}"),
        ("PUT", f"archetype/{SID}"),
        ("DELETE", "archetype"),
        ("PUT", "archetype"),
        ("DELETE", f"modifier/{SID}"),
        ("PUT", f"modifier/{SID}"),
        ("DELETE", "modifier"),
        ("PUT", "modifier"),
        ("POST", "archetypeResolution"),
        ("PUT", "archetypeResolution"),
        ("PATCH", "archetypeResolution"),
        ("DELETE", "archetypeResolution"),
    ],
)
def test_negative_registry_routes_match_no_handler(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    # V-2 (threat-model T-3): retire-never-delete is structural — the router
    # matches no handler and answers the delivered TMF 404.
    called: list[str] = []
    for module in (archetypes, modifiers, resolution):
        for attribute in (
            "list_handler",
            "create_handler",
            "item_handler",
            "resolve_handler",
        ):
            if hasattr(module, attribute):
                monkeypatch.setattr(module, attribute, _spy(attribute, called))
    result = router.handler(
        make_api_event(
            method=method, path=f"{BASE}/{path}", headers={"Idempotency-Key": "k"}
        ),
        None,
    )
    body = json.loads(result["body"])
    assert result["statusCode"] == 404
    assert body["code"] == "404" and body["reason"] == "NotFound"
    assert called == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", f"archetype/{SID}"),
        ("PUT", f"archetype/{SID}"),
        ("DELETE", f"modifier/{SID}"),
        ("PUT", f"modifier/{SID}"),
        ("POST", "archetypeResolution"),
    ],
)
def test_negative_registry_routes_write_nothing(
    api: Api, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    # Seed one definition of each kind so a smuggled delete or update would show.
    api.store.archetypes[SID] = {"id": SID, "code": "ship-and-bill", "status": "active"}
    api.store.modifiers[SID] = {"id": SID, "code": "install", "status": "active"}
    before = api.store.snapshot()
    audit_calls: list[str] = []
    outbox_calls: list[str] = []

    def _record(bucket: list[str], label: str) -> Any:
        def spy(*_args: Any, **_kwargs: Any) -> None:
            bucket.append(label)

        return spy

    monkeypatch.setattr(audit, "write", _record(audit_calls, "audit"))
    monkeypatch.setattr(
        events,
        "write_archetype_state_change_event",
        _record(outbox_calls, "archetype-event"),
    )
    monkeypatch.setattr(
        events,
        "write_modifier_state_change_event",
        _record(outbox_calls, "modifier-event"),
    )
    status, body, headers = api.call(
        method,
        path,
        {"status": "retired"},
        headers={"Idempotency-Key": "neg-1", "X-Correlation-Id": "corr-neg"},
    )
    assert status == 404 and body["code"] == "404" and body["reason"] == "NotFound"
    assert headers["x-correlation-id"] == "corr-neg"
    assert api.store.snapshot() == before
    assert api.store.writes == [] and api.sink.events == []
    assert api.vp.calls == []
    assert audit_calls == [] and outbox_calls == []


def test_invalid_correlation_id_is_replaced_not_echoed(api: Api) -> None:
    bad = "x" * 65
    _, _, headers = api.call(
        "GET", "serviceSpecification", headers={"X-Correlation-Id": bad}
    )
    assert headers["x-correlation-id"] != bad and len(headers["x-correlation-id"]) <= 64
    _, _, headers = api.call("GET", "nowhere", headers={"X-Correlation-Id": "bad id!"})
    assert headers["x-correlation-id"] != "bad id!"
    _, _, headers = api.call("GET", "serviceSpecification")
    assert headers["x-correlation-id"]  # generated when absent


# -- body limits (TM-SC-2) --------------------------------------------------------------------


def test_body_limits_are_enforced_on_the_raw_body(api: Api) -> None:
    key = {"Idempotency-Key": "k1"}
    big = json.dumps({"name": "x" * (config.MAX_BODY_BYTES + 1), "serviceRole": "CFS"})
    for method, path in (("POST", "serviceSpecification"), ("POST", "decompositionRule"),
                         ("POST", "decompositionEvaluation"), ("PATCH", f"decompositionRule/{SID}")):  # fmt: skip
        status, body, _ = api.call(method, path, raw_body=big, headers=key)
        assert status == 400 and body["reason"] == "InvalidInput", path
    ok = api.call(
        "POST",
        "serviceSpecification",
        {"name": "n" * 200, "serviceRole": "CFS"},
        headers=key,
    )
    assert ok[0] == 201


def test_pattern_routes_allow_up_to_256_kb(api: Api) -> None:
    key = {"Idempotency-Key": "k2"}
    mid = json.dumps(
        {"name": "x" * (100 * 1024), "serviceSpecification": {"id": SID}, "steps": []}
    )
    status, body, _ = api.call("POST", "fulfillmentPattern", raw_body=mid, headers=key)
    assert (
        status != 400
        or body["reason"] != "InvalidInput"
        or "size limit" not in (body.get("message") or "")
    )
    huge = json.dumps({"name": "x" * (config.MAX_PATTERN_BODY_BYTES + 10)})
    status, body, _ = api.call("POST", "fulfillmentPattern", raw_body=huge, headers=key)
    assert status == 400 and "size limit" in body["message"]
    status, body, _ = api.call(
        "PATCH", f"fulfillmentPattern/{SID}", raw_body=huge, headers=key
    )
    assert status == 400 and "size limit" in body["message"]
    # the dry run and other pattern routes keep the 64 KB bound
    status, body, _ = api.call(
        "POST", f"fulfillmentPattern/{SID}/dryRun", raw_body=mid, headers=key
    )
    assert status == 400 and "size limit" in body["message"]


def test_base64_bodies_are_measured_decoded(api: Api) -> None:
    import base64

    raw = json.dumps({"name": "n", "serviceRole": "CFS"})
    event = make_api_event(method="POST", path=f"{BASE}/serviceSpecification",
                           headers={"Idempotency-Key": "k3"}, body=base64.b64encode(raw.encode()).decode())  # fmt: skip
    event["isBase64Encoded"] = True
    assert router.handler(event, None)["statusCode"] == 201
    big = base64.b64encode(b"x" * (config.MAX_BODY_BYTES + 1)).decode()
    event = make_api_event(method="POST", path=f"{BASE}/serviceSpecification", body=big)
    event["isBase64Encoded"] = True
    assert router.handler(event, None)["statusCode"] == 400


# -- authentication ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), [(r[0], r[1]) for r in ROUTES])
def test_unauthenticated_callers_get_a_tmf_401(method: str, path: str) -> None:
    result = router.handler(
        make_api_event(
            method=method, path=f"{BASE}/{path}", headers={"Idempotency-Key": "k"}
        ),
        None,
    )
    body = json.loads(result["body"])
    assert result["statusCode"] == 401 and body["code"] == "401" and body["reason"]


def test_unauthenticated_dry_run_is_rejected() -> None:
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/fulfillmentPattern/{SID}/dryRun", body={}
        ),
        None,
    )
    assert result["statusCode"] == 401


# -- authorization (fail closed) ------------------------------------------------------------------------------------


def test_service_designer_is_authorized_and_the_decision_names_the_action(
    api: Api,
) -> None:
    status, _, _ = api.call(
        "POST",
        "serviceSpecification",
        {"name": "n", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "a1"},
    )
    assert status == 201
    call = api.vp.calls[0]
    assert call["action"]["actionId"] == "manageServiceCatalog"
    assert call["resource"]["entityType"] == "ServiceCatalogResource"
    assert call["principal"] == {
        "entityType": "User",
        "entityId": SERVICE_DESIGNER.subject,
    }


@pytest.mark.parametrize("caller", [CATALOG_MANAGER, PM, M2M])
def test_a_denied_caller_is_forbidden_on_every_mutation_and_nothing_changes(
    api: Api, caller: Any
) -> None:
    api.vp.decision = "DENY"
    api.as_caller(caller)
    key = {"Idempotency-Key": "d1"}
    for method, path, body in (
        ("POST", "serviceSpecification", {"name": "n", "serviceRole": "CFS"}),
        ("PATCH", f"serviceSpecification/{SID}", {"description": "x"}),
        ("DELETE", f"serviceSpecification/{SID}", None),
        ("PUT", f"serviceSpecification/{SID}/fulfillmentPatternRef", {"id": SID}),
        ("DELETE", f"serviceSpecification/{SID}/fulfillmentPatternRef", None),
        (
            "POST",
            "fulfillmentPattern",
            {"serviceSpecification": {"id": SID}, "steps": []},
        ),
        ("PATCH", f"fulfillmentPattern/{SID}", {"name": "x"}),
        ("DELETE", f"fulfillmentPattern/{SID}", None),
        ("POST", f"fulfillmentPattern/{SID}/dryRun", {"sampleOrderItem": {}}),
        (
            "POST",
            "decompositionRule",
            {"productSpecificationVersionId": SID, "targets": []},
        ),
        ("PATCH", f"decompositionRule/{SID}", {"lifecycleStatus": "active"}),
        ("DELETE", f"decompositionRule/{SID}", None),
    ):
        status, err, _ = api.call(method, path, body, headers=key)
        assert (status, err["reason"]) == (403, "Forbidden"), (method, path)
    assert api.store.specs == {} and api.store.writes == []


def test_a_policy_outage_fails_closed_with_503_and_reads_are_unaffected(
    api: Api,
) -> None:
    api.vp.raises = RuntimeError("vp down")
    status, body, _ = api.call(
        "POST",
        "serviceSpecification",
        {"name": "n", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "o1"},
    )
    assert (status, body["reason"]) == (503, "PolicyServiceUnavailable")
    assert api.store.specs == {}
    assert api.call("GET", "serviceSpecification")[0] == 200


def test_force_fail_toggle_never_allows(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    status, body, _ = api.call(
        "POST",
        "serviceSpecification",
        {"name": "n", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "o2"},
    )
    assert (status, body["reason"]) == (503, "PolicyServiceUnavailable")


@pytest.mark.parametrize("caller", [PM, CATALOG_MANAGER, M2M])
def test_any_authenticated_caller_can_read_without_a_policy_call(
    api: Api, caller: Any
) -> None:
    api.as_caller(caller)
    for path in ("serviceSpecification", "fulfillmentPattern", "decompositionRule"):
        assert api.call("GET", path)[0] == 200
    assert (
        api.call(
            "POST", "decompositionEvaluation", {"productSpecificationVersionId": SID}
        )[0]
        == 200
    )
    assert api.vp.calls == []


# -- ids, paging and the error model ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resource", ["serviceSpecification", "fulfillmentPattern", "decompositionRule"]
)
def test_non_uuid_ids_are_404(api: Api, resource: str) -> None:
    for method in ("GET", "PATCH", "DELETE"):
        status, body, _ = api.call(
            method, f"{resource}/not-a-uuid", {"x": 1} if method == "PATCH" else None
        )
        assert status == 404 and body["reason"] == "NotFound", (resource, method)


@pytest.mark.parametrize(
    "resource", ["serviceSpecification", "fulfillmentPattern", "decompositionRule"]
)
@pytest.mark.parametrize(
    "query", ["offset=", "limit=", "offset=-1", "limit=0", "limit=1001", "limit=abc"]
)
def test_bad_paging_is_400(api: Api, resource: str, query: str) -> None:
    status, body, _ = api.call("GET", resource, query=query)
    assert (status, body["reason"]) == (400, "InvalidInput")


def test_unexpected_exceptions_are_a_contained_500(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(deps, "spec_service", boom)
    status, body, _ = api.call("GET", "serviceSpecification")
    assert status == 500 and "secret internal detail" not in json.dumps(body)


def test_fake_policy_client_type() -> None:
    assert FakePolicyClient().decision == "ALLOW"
