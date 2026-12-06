"""RuleService + EvaluationService (task 3.9): scenario-level unit tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response
from memstore import MemStore, RecordingSink, install

from service_catalog.evaluation import EvaluationService
from service_catalog.product_catalog_client import ProductCatalogClient, ProductSpecView
from service_catalog.rules import RuleService
from service_catalog.specs import SpecService

SENTINEL = "SENTINEL-TOKEN-0a1b2c3d-do-not-leak"
AUTH = f"Bearer {SENTINEL}"
PSV = str(uuid.uuid4())


class FakeCatalog:
    """Scripted product-catalog double (state, characteristics, links, fault modes)."""

    def __init__(self) -> None:
        self.specs: dict[str, ProductSpecView] = {}
        self.fault: TmfApiError | None = None
        self.calls: list[tuple[str, str, str | None]] = []

    def put(self, state: str = "active", chars: dict[str, str] | None = None,
            links: tuple[tuple[str, str], ...] = (), spec_id: str = PSV) -> None:  # fmt: skip
        self.specs[spec_id] = ProductSpecView(
            spec_id,
            state,
            chars or {"bandwidthMbps": "integer", "tier": "string"},
            links,
        )

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        self.calls.append((spec_id, authorization, correlation_id))
        if self.fault is not None:
            raise self.fault
        if spec_id not in self.specs:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message=f"{spec_id} not found",
            )
        return self.specs[spec_id]


class Env:
    def __init__(self, store: MemStore, repository: Any, sink: RecordingSink) -> None:
        self.store, self.sink = store, sink
        self.catalog = FakeCatalog()
        self.catalog.put()
        self.specs = SpecService(repository, sink=sink)
        self.rules = RuleService(repository, self.catalog, sink=sink)
        self.evaluation = EvaluationService(repository)

    def spec(
        self,
        role: str = "CFS",
        name: str = "svc",
        *,
        state: str = "active",
        chars: list[dict[str, Any]] | None = None,
    ) -> str:
        body: dict[str, Any] = {"name": name, "serviceRole": role,
                                "characteristics": chars if chars is not None else [{"name": "bandwidth", "valueType": "integer"}]}  # fmt: skip
        sid = str(self.specs.create(body)["id"])
        for step in ("test", "active", "retired"):
            if state == "draft":
                break
            self.specs.update(sid, {"lifecycleStatus": step})
            if step == state:
                break
        return sid

    def create(self, body: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        target = {
            "serviceSpecificationId": kw.pop("spec", None) or self.spec(),
            "serviceRole": "CFS",
            "multiplicity": "perItem",
        }
        payload = body or {
            "productSpecificationVersionId": PSV,
            "targets": [target],
            **kw,
        }
        return self.rules.create(payload, authorization=AUTH, correlation_id="corr-1")

    def rule_events(self) -> list[tuple[str, str, str, str]]:
        return [e for e in self.sink.events if e[0] == "rule"]

    def update(self, rule_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        return self.rules.update(
            rule_id, patch, authorization=AUTH, correlation_id="corr-1"
        )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    store, sink = MemStore(), RecordingSink()
    yield Env(store, install(monkeypatch, store), sink)


def err(call: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as ei:
        call()
    return ei.value


def target(
    spec_id: str, role: str = "CFS", multiplicity: str = "perItem", **kw: Any
) -> dict[str, Any]:
    return {
        "serviceSpecificationId": spec_id,
        "serviceRole": role,
        "multiplicity": multiplicity,
        **kw,
    }


# -- create ------------------------------------------------------------------------------------------


def test_save_a_valid_rule(env: Env) -> None:
    cfs, rfs = env.spec("CFS", "cfs"), env.spec("RFS", "rfs")
    env.catalog.put(links=((cfs, "CFS"),))
    cond = [
        {
            "characteristic": "bandwidthMbps",
            "op": "between",
            "value": {"min": 100, "max": 1000},
        }
    ]
    rule = env.create(
        condition=cond,
        targets=[target(cfs, "CFS", "perSite", characteristicMappings=[{"from": "bandwidthMbps", "to": "bandwidth"}]), target(rfs, "RFS")],
    )  # fmt: skip
    assert (
        rule["lifecycleStatus"],
        rule["versionNumber"],
        rule["conditionVersion"],
    ) == ("draft", 1, "1")
    assert rule["productSpecificationVersionId"] == PSV and rule["condition"] == cond
    assert [
        (t["serviceSpecificationId"], t["productLinkCheck"]) for t in rule["targets"]
    ] == [(cfs, "linked"), (rfs, "notLinked")]
    assert rule["targets"][0]["characteristicMappings"] == [
        {"from": "bandwidthMbps", "to": "bandwidth"}
    ]
    assert env.rules.get(rule["id"]) == rule
    assert env.create()["versionNumber"] == 2  # max+1 per product spec version
    assert env.rule_events() == []  # creation publishes nothing
    assert env.catalog.calls[0] == (
        PSV,
        AUTH,
        "corr-1",
    )  # the caller's token is forwarded


def test_rule_referencing_a_retired_or_inactive_service_specification_is_rejected(
    env: Env,
) -> None:
    for state in ("retired", "draft", "test"):
        sid = env.spec(state=state)
        e = err(lambda sid=sid: env.create(spec=sid))
        assert (
            e.reason == "ReferenceNotActive"
            and sid in (e.message or "")
            and state in (e.message or "")
        )
    assert env.store.rules == []


def test_unknown_service_specification_and_product_specification(env: Env) -> None:
    assert err(lambda: env.create(spec=str(uuid.uuid4()))).reason == "UnknownReference"
    assert err(lambda: env.create(spec="not-a-uuid")).reason == "UnknownReference"
    missing = str(uuid.uuid4())
    e = err(
        lambda: env.create(
            {"productSpecificationVersionId": missing, "targets": [target(env.spec())]}
        )
    )
    assert e.reason == "UnknownReference" and missing in (e.message or "")
    calls = len(env.catalog.calls)
    e = err(
        lambda: env.create(
            {
                "productSpecificationVersionId": "ps-does-not-exist",
                "targets": [target(env.spec())],
            }
        )
    )
    assert e.reason == "UnknownReference"
    assert (
        len(env.catalog.calls) == calls
    )  # non-UUID: rejected before any upstream call
    assert env.store.rules == []


def test_upstream_failure_is_503_and_stores_nothing(env: Env) -> None:
    env.catalog.fault = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="down",
    )
    e = err(lambda: env.create())
    assert (e.kind, e.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert env.store.rules == []


def test_condition_referencing_an_undeclared_characteristic_is_rejected(
    env: Env,
) -> None:
    e = err(
        lambda: env.create(
            condition=[{"characteristic": "colour", "op": "eq", "value": "red"}]
        )
    )
    assert e.reason == "InvalidCondition" and "colour" in (e.message or "")
    bad_type = [{"characteristic": "bandwidthMbps", "op": "eq", "value": "fast"}]
    assert err(lambda: env.create(condition=bad_type)).reason == "InvalidCondition"
    assert env.store.rules == []


def test_role_mismatch_is_rejected(env: Env) -> None:
    cfs = env.spec("CFS")
    e = err(lambda: env.create(targets=[target(cfs, "RFS")]))
    assert (
        e.reason == "RoleMismatch"
        and "RFS" in (e.message or "")
        and "CFS" in (e.message or "")
    )
    env.catalog.put(
        links=((cfs, "RFS"),)
    )  # product links it as RFS while the spec (and target) say CFS
    e = err(lambda: env.create(targets=[target(cfs, "CFS")]))
    assert e.reason == "RoleMismatch" and "product-catalog links it as RFS" in (
        e.message or ""
    )


def test_matching_links_are_accepted_and_unlinked_targets_are_recorded(
    env: Env,
) -> None:
    linked, free = env.spec("CFS", "a"), env.spec("CFS", "b")
    env.catalog.put(links=((linked, "CFS"),))
    rule = env.create(targets=[target(linked), target(free)])
    assert [t["productLinkCheck"] for t in rule["targets"]] == ["linked", "notLinked"]


def test_mappings_must_reference_declared_characteristics(env: Env) -> None:
    sid = env.spec()
    e = err(
        lambda: env.create(
            targets=[
                target(
                    sid,
                    characteristicMappings=[{"from": "bandwidthMbps", "to": "nope"}],
                )
            ]
        )
    )
    assert e.reason == "InvalidMapping" and "nope" in (e.message or "")
    e = err(
        lambda: env.create(
            targets=[
                target(
                    sid, characteristicMappings=[{"from": "ghost", "to": "bandwidth"}]
                )
            ]
        )
    )
    assert e.reason == "InvalidMapping" and "ghost" in (e.message or "")


@pytest.mark.parametrize(
    "build",
    [
        lambda s: {"targets": [target(s), target(s)]},  # same target twice
        lambda s: {
            "targets": [
                target(
                    s,
                    characteristicMappings=[
                        {"from": "a", "to": "x"},
                        {"from": "b", "to": "x"},
                    ],
                )
            ]
        },
        lambda s: {"targets": []},
        lambda s: {"targets": "no"},
        lambda s: {"targets": [target(s, serviceRole="XFS")]},
        lambda s: {"targets": [target(s, multiplicity="perGalaxy")]},
        lambda s: {"targets": [{**target(s), "lifecycleStatus": "active"}]},
        lambda s: {"targets": [target(s)], "lifecycleStatus": "active"},
        lambda s: {"targets": [target(s)], "condition": "no"},
        lambda s: {"targets": [target(s, characteristicMappings=[{"from": "a"}])]},
        lambda s: {
            "targets": [
                target(s, characteristicMappings=[{"from": "a", "to": "b"}] * 51)
            ]
        },
    ],
)
def test_invalid_shapes_are_400_before_any_upstream_call(env: Env, build: Any) -> None:
    body = {"productSpecificationVersionId": PSV, **build(env.spec())}
    assert err(lambda: env.create(body)).reason == "InvalidInput"
    assert env.catalog.calls == [] and env.store.rules == []


def test_twenty_one_targets_is_rejected(env: Env) -> None:
    targets = [target(str(uuid.uuid4())) for _ in range(21)]
    assert err(lambda: env.create(targets=targets)).reason == "InvalidInput"
    assert (
        err(lambda: env.rules.create("x", authorization=AUTH)).reason == "InvalidInput"
    )


# -- activation ---------------------------------------------------------------------------------------------


def test_activating_a_new_version_retires_the_previous_and_publishes_both_events(
    env: Env,
) -> None:
    sid = env.spec()
    v1 = env.create(spec=sid)
    assert (
        env.update(v1["id"], {"lifecycleStatus": "active"})["lifecycleStatus"]
        == "active"
    )
    assert env.rule_events() == [("rule", v1["id"], "draft", "active")]
    v2 = env.create(spec=sid)
    env.sink.events.clear()
    assert (
        env.update(v2["id"], {"lifecycleStatus": "active"})["lifecycleStatus"]
        == "active"
    )
    assert env.sink.events == [
        ("rule", v1["id"], "active", "retired"),
        ("rule", v2["id"], "draft", "active"),
    ]
    states = sorted(r["lifecycle_status"] for r in env.store.rules)
    assert states == ["active", "retired"]  # exactly one active


def test_activation_requires_a_test_or_active_product_specification(env: Env) -> None:
    rule = env.create()
    for state in ("draft", "retired"):
        env.catalog.put(state=state)
        e = err(lambda: env.update(rule["id"], {"lifecycleStatus": "active"}))
        assert (
            e.reason == "ReferenceNotActive"
            and PSV in (e.message or "")
            and state in (e.message or "")
        )
    env.catalog.put(
        state="test"
    )  # a rule may be activated while the product spec is in `test`
    assert (
        env.update(rule["id"], {"lifecycleStatus": "active"})["lifecycleStatus"]
        == "active"
    )


def test_activation_rechecks_that_targets_are_still_active(env: Env) -> None:
    sid = env.spec()
    rule = env.create(spec=sid)
    env.specs.update(sid, {"lifecycleStatus": "retired"})
    e = err(lambda: env.update(rule["id"], {"lifecycleStatus": "active"}))
    assert e.reason == "ReferenceNotActive" and sid in (e.message or "")
    assert (
        env.rules.get(rule["id"])["lifecycleStatus"] == "draft"
        and env.rule_events() == []
    )


def test_activation_refreshes_the_product_link_check(env: Env) -> None:
    sid = env.spec()
    rule = env.create(spec=sid)
    assert rule["targets"][0]["productLinkCheck"] == "notLinked"
    env.catalog.put(links=((sid, "CFS"),))
    assert (
        env.update(rule["id"], {"lifecycleStatus": "active"})["targets"][0][
            "productLinkCheck"
        ]
        == "linked"
    )


def test_editing_an_active_rule_version_is_refused_without_an_upstream_call(
    env: Env,
) -> None:
    rule = env.create()
    env.update(rule["id"], {"lifecycleStatus": "active"})
    calls, before = len(env.catalog.calls), env.rules.get(rule["id"])
    e = err(lambda: env.update(rule["id"], {"condition": []}))
    assert e.reason == "StateConflict" and "new version must be created" in (
        e.message or ""
    )
    assert env.rules.get(rule["id"]) == before and len(env.catalog.calls) == calls


def test_draft_edit_revalidates_and_replaces_content(env: Env) -> None:
    rule = env.create()
    other = env.spec("RFS", "other")
    cond = [{"characteristic": "tier", "op": "in", "value": ["gold", "silver"]}]
    out = env.update(
        rule["id"], {"condition": cond, "targets": [target(other, "RFS", "perSite")]}
    )
    assert (
        out["condition"] == cond
        and out["targets"][0]["serviceSpecificationId"] == other
    )
    assert (
        err(
            lambda: env.update(
                rule["id"],
                {"condition": [{"characteristic": "colour", "op": "eq", "value": 1}]},
            )
        ).reason
        == "InvalidCondition"
    )
    assert (
        env.rules.get(rule["id"])["condition"] == cond
    )  # a failed edit changes nothing
    assert (
        env.update(rule["id"], {"targets": [target(other, "RFS")]})["condition"] == cond
    )


def test_retire_and_invalid_transitions(env: Env) -> None:
    rule = env.create()
    for target_state in ("retired", "draft", "bogus"):
        assert err(
            lambda s=target_state: env.update(rule["id"], {"lifecycleStatus": s})
        ).reason in {"StateConflict", "InvalidInput"}
    env.update(rule["id"], {"lifecycleStatus": "active"})
    assert (
        err(lambda: env.update(rule["id"], {"lifecycleStatus": "active"})).reason
        == "StateConflict"
    )
    env.sink.events.clear()
    assert (
        env.update(rule["id"], {"lifecycleStatus": "retired"})["lifecycleStatus"]
        == "retired"
    )
    assert env.rule_events() == [("rule", rule["id"], "active", "retired")]
    e = err(lambda: env.update(rule["id"], {"lifecycleStatus": "active"}))
    assert e.reason == "StateConflict" and "retired → active" in (e.message or "")


@pytest.mark.parametrize(
    "patch",
    [
        {"productSpecificationVersionId": PSV},
        {"versionNumber": 2},
        {"lifecycleStatus": None},
        {"condition": None},
        "x",
    ],
)
def test_invalid_patch_bodies(env: Env, patch: Any) -> None:
    rule = env.create()
    assert err(lambda: env.update(rule["id"], patch)).reason == "InvalidInput"


def test_delete_and_listing(env: Env) -> None:
    a, b = env.create(), env.create()
    env.update(b["id"], {"lifecycleStatus": "active"})
    env.rules.delete(a["id"])
    assert err(lambda: env.rules.get(a["id"])).kind is TmfErrorKind.NOT_FOUND
    assert err(lambda: env.rules.delete(b["id"])).reason == "StateConflict"
    assert env.rules.list(offset=0, limit=10, product_spec_id=PSV.upper())[0] == 1
    assert env.rules.list(offset=0, limit=10, lifecycle_status="active")[0] == 1
    assert env.rules.list(offset=0, limit=10, lifecycle_status="draft")[0] == 0
    assert (
        err(lambda: env.rules.list(offset=0, limit=1, product_spec_id="x")).reason
        == "InvalidInput"
    )
    assert (
        err(lambda: env.rules.list(offset=0, limit=1, lifecycle_status="x")).reason
        == "InvalidInput"
    )
    for call in (
        lambda: env.rules.get("x"),
        lambda: env.update("x", {}),
        lambda: env.rules.delete("x"),
    ):
        assert err(call).kind is TmfErrorKind.NOT_FOUND


# -- token never leaks (TM-SC-3) ----------------------------------------------------------------------------------


def test_token_reaches_only_the_catalog_port_and_no_outputs(env: Env) -> None:
    rule = env.create()
    env.update(rule["id"], {"lifecycleStatus": "active"})
    assert all(call[1] == AUTH for call in env.catalog.calls)
    dumped = json.dumps(
        [env.rules.get(rule["id"]), env.store.snapshot()[0:1] and "x", env.sink.events],
        default=str,
    )
    assert SENTINEL not in dumped
    env.catalog.fault = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="down",
    )
    e = err(lambda: env.create())
    assert SENTINEL not in json.dumps(tmf_error_response(e)[1])


def test_real_client_failure_through_the_service_never_leaks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import socket

    store, sink = MemStore(), RecordingSink()
    repository = install(monkeypatch, store)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    client = ProductCatalogClient(f"http://127.0.0.1:{port}/api", allow_http=True)
    service = RuleService(repository, client, sink=sink)
    sid = SpecService(repository).create({"name": "n", "serviceRole": "CFS"})["id"]
    caplog.set_level("DEBUG")
    with pytest.raises(TmfApiError) as ei:
        service.create(
            {"productSpecificationVersionId": PSV, "targets": [target(sid)]},
            authorization=AUTH,
        )
    assert ei.value.reason == "UpstreamUnavailable"
    assert SENTINEL not in caplog.text and SENTINEL not in json.dumps(
        tmf_error_response(ei.value)[1]
    )
    assert store.rules == [] and sink.events == []


# -- evaluation ---------------------------------------------------------------------------------------------------------


def _active_rule(
    env: Env, condition: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    cfs, rfs = env.spec("CFS", "cfs"), env.spec("RFS", "rfs")
    rule = env.create(
        condition=condition or [],
        targets=[target(cfs, "CFS", "perSite", characteristicMappings=[{"from": "bandwidthMbps", "to": "bandwidth"}]), target(rfs, "RFS")],
    )  # fmt: skip
    return env.update(rule["id"], {"lifecycleStatus": "active"})


def evaluate_body(**kw: Any) -> dict[str, Any]:
    return {
        "productSpecificationVersionId": PSV,
        "characteristics": {"bandwidthMbps": 500},
        "sites": [{"id": "A"}, {"id": "B"}],
        **kw,
    }


def test_evaluation_matches_stamps_the_version_and_expands_per_site(env: Env) -> None:
    rule = _active_rule(
        env,
        [
            {
                "characteristic": "bandwidthMbps",
                "op": "between",
                "value": {"min": 100, "max": 1000},
            }
        ],
    )
    out = env.evaluation.evaluate(evaluate_body())
    assert (out["outcome"], out["ruleVersionId"], out["ruleVersionNumber"]) == (
        "MATCHED",
        rule["id"],
        1,
    )
    assert [(r["multiplicity"], r["siteId"]) for r in out["results"]] == [
        ("perSite", "A"),
        ("perSite", "B"),
        ("perItem", None),
    ]
    assert out["results"][0]["characteristics"] == {"bandwidth": 500}
    assert (
        env.evaluation.evaluate(evaluate_body()) == out
    )  # same input decomposes identically


def test_evaluation_outcomes_are_not_errors(env: Env) -> None:
    none = env.evaluation.evaluate(evaluate_body())
    assert none == {
        "productSpecificationVersionId": PSV,
        "outcome": "NO_ACTIVE_RULE",
        "results": [],
    }
    _active_rule(env, [{"characteristic": "bandwidthMbps", "op": "eq", "value": 10}])
    miss = env.evaluation.evaluate(evaluate_body())
    assert (
        miss["outcome"] == "NO_APPLICABLE_RULE"
        and miss["results"] == []
        and miss["ruleVersionNumber"] == 1
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"productSpecificationVersionId": "ps-1"},
        evaluate_body(sites=[{"id": f"s{i}"} for i in range(101)]),
        evaluate_body(sites=[{"id": "a"}, {"id": "a"}]),
        evaluate_body(sites=["a"]),
        evaluate_body(sites=[{"id": []}]),  # non-string site id → 400, not 500 (m-0140)
        evaluate_body(sites=[{"id": 5}]),
        evaluate_body(sites=[{"id": "bad id"}]),
        evaluate_body(characteristics={"x": "y" * 257}),
        evaluate_body(characteristics={"bad name": 1}),
        evaluate_body(characteristics={f"c{i}": 1 for i in range(101)}),
        evaluate_body(characteristics={"a": [1]}),
        evaluate_body(extra=1),
        "nope",
    ],
)
def test_evaluation_bounds_are_400_invalid_input(env: Env, body: Any) -> None:
    assert err(lambda: env.evaluation.evaluate(body)).reason == "InvalidInput"
