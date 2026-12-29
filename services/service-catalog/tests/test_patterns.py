"""PatternService + DryRunService (task 3.8): scenario-level unit tests."""

from __future__ import annotations

import copy
import inspect
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import MemStore, RecordingSink, install
from service_catalog_fakedb import Provider, ScriptedDB

from service_catalog import repository as repo
from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.patterns import (
    DryRunService,
    PatternInvalidError,
    PatternService,
    pattern_etag,
)
from service_catalog.seed import ACT1_PATTERN
from service_catalog.specs import SpecService

KNOWN = ConfigKnownSystems.from_env({})
SAMPLE: dict[str, Any] = {
    "sampleOrderItem": {
        "productSpecificationVersionId": str(uuid.uuid4()),
        "characteristics": {"bandwidthMbps": 100},
        "sites": [{"id": "A"}, {"id": "B", "name": "Site B"}, {"id": "C"}],
    }
}


def step(step_id: str = "a", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id, "kind": "callSystem", "system": "oso", "operation": "doIt",
        "completionMode": "callback", "dependsOn": [], "timeout": "P1D", "ponr": False,
        "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S",
                        "backoffCoefficient": 2, "maxInterval": "PT1M"},
    }  # fmt: skip
    return {**base, **kw}


class Env:
    def __init__(
        self, store: MemStore, repository: repo.Repository, sink: RecordingSink
    ) -> None:
        self.store, self.sink = store, sink
        self.specs = SpecService(repository, sink=sink)
        self.patterns = PatternService(repository, KNOWN, sink=sink)
        self.dry = DryRunService(repository, KNOWN)

    def spec(self, name: str = "CFS one") -> str:
        return str(self.specs.create({"name": name, "serviceRole": "CFS"})["id"])

    def pattern(
        self, spec_id: str | None = None, steps: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return self.patterns.create(
            {
                "serviceSpecification": {"id": spec_id or self.spec()},
                "steps": steps or [step()],
            }
        )

    def to_test(self, pid: str) -> None:
        self.patterns.update(pid, {"lifecycleStatus": "test"})

    def publish(self, pid: str) -> dict[str, Any]:
        self.to_test(pid)
        self.dry.run(pid, SAMPLE, "u")
        return self.patterns.update(pid, {"lifecycleStatus": "published"})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    store, sink = MemStore(), RecordingSink()
    yield Env(store, install(monkeypatch, store), sink)


def err(call: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as ei:
        call()
    return ei.value


# -- create ---------------------------------------------------------------------------------


def test_compose_and_store_a_pattern(env: Env) -> None:
    sid = env.spec()
    steps = copy.deepcopy(ACT1_PATTERN["steps"])
    created = env.patterns.create(
        {"serviceSpecification": {"id": sid}, "name": "v1", "steps": steps}
    )
    assert created["lifecycleStatus"] == "draft" and created["version"] == 1
    assert created["stepCount"] == 8 and created["dryRunValidated"] is False
    assert created["serviceSpecification"] == {"id": sid}
    by_id = {s["id"]: s for s in created["steps"]}
    assert by_id["design"]["compensatedBy"] == "cancel-design"  # exposed on read
    assert by_id["secure-site"]["compensatedBy"] == "unsecure-site"
    assert [s["id"] for s in created["steps"]] == sorted(by_id)  # canonical order
    resource, etag = env.patterns.get(created["id"])
    assert resource == created and etag == pattern_etag(
        env.store.patterns[created["id"]]
    )
    assert etag == f'W/"{created["contentSha256"][:16]}-draft"'
    assert (
        env.patterns.create({"serviceSpecification": {"id": sid}, "steps": [step()]})[
            "version"
        ]
        == 2
    )


def test_invalid_pattern_reports_phase_ordered_errors_and_stores_nothing(
    env: Env,
) -> None:
    bad = [step("a", dependsOn=["b"]), step("b", dependsOn=["a"])]
    del bad[0]["retryPolicy"]
    e = err(lambda: env.pattern(steps=bad))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [i.code for i in e.issues] == [
        "MissingRetryPolicy"
    ]  # phase 3 beats the cycle (phase 5)
    assert e.message == e.issues[0].message
    cyc = err(
        lambda: env.pattern(
            steps=[step("a", dependsOn=["b"]), step("b", dependsOn=["a"])]
        )
    )
    assert (
        isinstance(cyc, PatternInvalidError)
        and cyc.issues[0].code == "CyclicDependency"
    )
    assert env.store.patterns == {}


@pytest.mark.parametrize(
    "body",
    [
        {"steps": [step()]},  # no serviceSpecification
        {"serviceSpecification": {"id": "x"}, "steps": [step()]},
        {"serviceSpecification": {"id": str(uuid.uuid4())}},  # neither steps nor copyFrom
        {"serviceSpecification": {"id": str(uuid.uuid4())}, "steps": [step()],
         "copyFrom": {"id": str(uuid.uuid4())}},  # both
        {"serviceSpecification": {"id": str(uuid.uuid4())}, "steps": "nope"},
        {"serviceSpecification": {"id": str(uuid.uuid4())}, "steps": [step()], "lifecycleStatus": "published"},
        {"serviceSpecification": {"id": str(uuid.uuid4()), "x": 1}, "steps": [step()]},
        "text",
    ],
)  # fmt: skip
def test_invalid_create_bodies(env: Env, body: Any) -> None:
    assert err(lambda: env.patterns.create(body)).reason in {
        "InvalidInput",
        "UnknownReference",
    }
    assert env.store.patterns == {}


def test_unknown_service_specification_and_retired_spec(env: Env) -> None:
    assert (
        err(lambda: env.pattern(spec_id=str(uuid.uuid4()))).reason == "UnknownReference"
    )
    sid = env.spec()
    for state in ("test", "active", "retired"):
        env.specs.update(sid, {"lifecycleStatus": state})
    assert err(lambda: env.pattern(spec_id=sid)).reason == "StateConflict"


def test_unknown_system_is_rejected(env: Env) -> None:
    e = err(lambda: env.pattern(steps=[step(system="ghost")]))
    assert isinstance(e, PatternInvalidError) and e.issues[0].code == "UnknownSystem"


def test_secret_shaped_value_is_rejected_via_the_service(env: Env) -> None:
    e = err(lambda: env.pattern(steps=[step(parameters={"apiKey": "x"})]))
    assert (
        isinstance(e, PatternInvalidError) and e.issues[0].code == "SecretShapedValue"
    )


# -- copyFrom ----------------------------------------------------------------------------------


def test_copy_from_copies_steps_only_across_specs(env: Env) -> None:
    source = env.publish(env.pattern(steps=copy.deepcopy(ACT1_PATTERN["steps"]))["id"])
    target_spec = env.spec("other")
    copied = env.patterns.create(
        {"serviceSpecification": {"id": target_spec}, "copyFrom": {"id": source["id"]}}
    )
    assert copied["lifecycleStatus"] == "draft" and copied["dryRunValidated"] is False
    assert (
        copied["serviceSpecification"] == {"id": target_spec} and copied["version"] == 1
    )
    assert (
        copied["steps"] == source["steps"]
        and copied["contentSha256"] == source["contentSha256"]
    )
    assert (
        env.patterns.get(source["id"])[0]["lifecycleStatus"] == "published"
    )  # source untouched


def test_copy_from_errors(env: Env) -> None:
    sid = env.spec()
    missing = {
        "serviceSpecification": {"id": sid},
        "copyFrom": {"id": str(uuid.uuid4())},
    }
    assert err(lambda: env.patterns.create(missing)).reason == "UnknownReference"
    bad = {"serviceSpecification": {"id": sid}, "copyFrom": {"id": "nope"}}
    assert err(lambda: env.patterns.create(bad)).reason == "UnknownReference"


# -- lifecycle + publication gate ----------------------------------------------------------------------


def test_publish_requires_a_successful_dry_run(env: Env) -> None:
    pid = env.pattern()["id"]
    env.to_test(pid)
    before = len(env.sink.events)
    e = err(lambda: env.patterns.update(pid, {"lifecycleStatus": "published"}))
    assert (e.kind, e.reason) == (TmfErrorKind.STATE_CONFLICT, "DryRunRequired")
    assert (
        env.patterns.get(pid)[0]["lifecycleStatus"] == "test"
        and len(env.sink.events) == before
    )


def test_successful_dry_run_enables_publication_and_publishes_one_event(
    env: Env,
) -> None:
    pid = env.pattern()["id"]
    env.to_test(pid)
    assert env.patterns.get(pid)[0]["dryRunValidated"] is False
    env.dry.run(pid, SAMPLE, "user-1")
    assert env.patterns.get(pid)[0]["dryRunValidated"] is True
    before = len(env.sink.events)
    out = env.patterns.update(pid, {"lifecycleStatus": "published"})
    assert out["lifecycleStatus"] == "published"
    assert env.sink.events[before:] == [("pattern", pid, "test", "published")]


def test_edit_invalidates_a_prior_dry_run(env: Env) -> None:
    pid = env.pattern()["id"]
    env.to_test(pid)
    env.dry.run(pid, SAMPLE, "u")
    edited = env.patterns.update(pid, {"steps": [step(), step("b", dependsOn=["a"])]})
    assert edited["dryRunValidated"] is False and edited["stepCount"] == 2
    assert (
        err(lambda: env.patterns.update(pid, {"lifecycleStatus": "published"})).reason
        == "DryRunRequired"
    )
    env.dry.run(pid, SAMPLE, "u")
    assert (
        env.patterns.update(pid, {"lifecycleStatus": "published"})["lifecycleStatus"]
        == "published"
    )


def test_edit_and_publish_in_one_patch_still_needs_a_fresh_dry_run(env: Env) -> None:
    pid = env.pattern()["id"]
    env.to_test(pid)
    env.dry.run(pid, SAMPLE, "u")
    e = err(
        lambda: env.patterns.update(
            pid, {"steps": [step("z")], "lifecycleStatus": "published"}
        )
    )
    assert e.reason == "DryRunRequired"


def test_valid_progression_through_the_lifecycle(env: Env) -> None:
    pid = env.pattern()["id"]
    env.publish(pid)
    assert (
        env.patterns.update(pid, {"lifecycleStatus": "retired"})["lifecycleStatus"]
        == "retired"
    )
    assert [e[2:] for e in env.sink.events if e[0] == "pattern"] == [
        ("draft", "test"), ("test", "published"), ("published", "retired"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("path", "target"),
    [((), "published"), ((), "draft"), ((), "retired"), (("test",), "draft"), (("test",), "test"),
     (("test", "published"), "test"), (("test", "published"), "draft"), (("test", "published", "retired"), "published")],
)  # fmt: skip
def test_invalid_transitions_are_409_and_publish_nothing(
    env: Env, path: tuple[str, ...], target: str
) -> None:
    pid = env.pattern()["id"]
    for state in path:
        if state == "published":
            env.dry.run(pid, SAMPLE, "u")
        env.patterns.update(pid, {"lifecycleStatus": state})
    before = len(env.sink.events)
    state = env.patterns.get(pid)[0]["lifecycleStatus"]
    e = err(lambda: env.patterns.update(pid, {"lifecycleStatus": target}))
    assert e.reason == "StateConflict" and f"{state} → {target}" in (e.message or "")
    assert (
        env.patterns.get(pid)[0]["lifecycleStatus"] == state
        and len(env.sink.events) == before
    )


@pytest.mark.parametrize(
    "patch",
    [{"serviceSpecification": {"id": "x"}}, {"id": "x"}, {"version": 3}, {"name": None},
     {"lifecycleStatus": "bogus"}, {"steps": "no"}, {"dslVersion": "2.0"}],
)  # fmt: skip
def test_invalid_patch_bodies(env: Env, patch: dict[str, Any]) -> None:
    pid = env.pattern()["id"]
    assert err(lambda: env.patterns.update(pid, patch)).reason in {
        "InvalidInput",
        "InvalidPattern",
    }


# -- immutability and references --------------------------------------------------------------------------------


def test_editing_a_referenced_published_version_is_rejected(env: Env) -> None:
    sid = env.spec()
    for state in ("test", "active"):
        env.specs.update(sid, {"lifecycleStatus": state})
    pid = env.pattern(spec_id=sid)["id"]
    env.publish(pid)
    env.specs.attach_pattern(sid, pid)
    before = env.patterns.get(pid)
    for patch in ({"steps": [step("zzz")]}, {"name": "renamed"}):
        e = err(lambda patch=patch: env.patterns.update(pid, patch))
        assert e.reason == "StateConflict" and "new version" in (e.message or "")
    assert env.patterns.get(pid) == before


def test_new_version_leaves_the_old_one_intact_and_identity_is_stable(env: Env) -> None:
    sid = env.spec()
    v1 = env.publish(env.pattern(spec_id=sid)["id"])
    v2 = env.pattern(spec_id=sid, steps=[step("only")])
    assert v2["version"] == 2 and v2["id"] != v1["id"]
    again, etag = env.patterns.get(v1["id"])
    assert (
        again == v1 and etag == env.patterns.get(v1["id"])[1]
    )  # in-flight plans keep resolving v1
    assert (again["id"], again["contentSha256"]) == (v1["id"], v1["contentSha256"])


def test_retiring_a_referenced_version_is_rejected(env: Env) -> None:
    sid = env.spec()
    for state in ("test", "active"):
        env.specs.update(sid, {"lifecycleStatus": state})
    pid = env.pattern(spec_id=sid)["id"]
    env.publish(pid)
    env.specs.attach_pattern(sid, pid)
    e = err(lambda: env.patterns.update(pid, {"lifecycleStatus": "retired"}))
    assert e.reason == "StateConflict" and sid in (e.message or "")
    env.specs.detach_pattern(sid)
    assert (
        env.patterns.update(pid, {"lifecycleStatus": "retired"})["lifecycleStatus"]
        == "retired"
    )


def _archetype_record(
    store: MemStore,
    code: str,
    *,
    base_pattern: str | None = None,
    variant_pattern: str | None = None,
    status: str = "active",
) -> dict[str, Any]:
    """Insert an archetype (and optional variant) directly into the mem store."""
    aid = str(uuid.uuid4())
    variants: list[dict[str, Any]] = []
    if variant_pattern is not None:
        variants.append(
            {
                "id": str(uuid.uuid4()),
                "archetype_id": aid,
                "position": 0,
                "pattern_id": variant_pattern,
                "ponr_milestone_override": None,
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            }
        )
    record: dict[str, Any] = {
        "id": aid,
        "code": code,
        "name": code,
        "description": None,
        "status": status,
        "pattern_id": base_pattern or str(uuid.uuid4()),
        "ponr_milestone": "Service activated",
        "applicable_modifiers": ["buildRequired"],
        "created_by": "user-1",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "variants": variants,
    }
    store.archetypes[aid] = record
    return record


@pytest.mark.parametrize(
    ("reference", "status", "code"),
    [
        ("base", "active", "managed-hardware-service"),
        ("variant", "active", "shared-connectivity"),
        ("base", "retired", "legacy-service"),
        ("variant", "retired", "legacy-variant-service"),
    ],
)
def test_retiring_a_pattern_referenced_by_an_archetype_is_refused(
    env: Env, reference: str, status: str, code: str
) -> None:
    pid = env.publish(env.pattern()["id"])["id"]
    if reference == "base":
        _archetype_record(env.store, code, base_pattern=pid, status=status)
    else:
        _archetype_record(env.store, code, variant_pattern=pid, status=status)
    before = env.patterns.get(pid)
    events_before = list(env.sink.events)
    e = err(lambda: env.patterns.update(pid, {"lifecycleStatus": "retired"}))
    assert e.kind is TmfErrorKind.STATE_CONFLICT and e.reason == "StateConflict"
    assert e.message == f"Cannot retire: referenced by archetype '{code}'"
    assert env.patterns.get(pid) == before
    assert before[0]["lifecycleStatus"] == "published"
    assert env.sink.events == events_before  # no FulfillmentPatternStateChangeEvent


def test_retiring_an_unreferenced_pattern_upserts_the_registry_guard(env: Env) -> None:
    pid = env.publish(env.pattern()["id"])["id"]
    out = env.patterns.update(pid, {"lifecycleStatus": "retired"})
    assert out["lifecycleStatus"] == "retired"
    assert env.store.registry_guard == {"archetype-registry": 1}
    assert env.store.writes[-2:] == ["upsert_registry_guard", "set_pattern_lifecycle"]
    assert env.sink.events[-1] == ("pattern", pid, "published", "retired")


def test_only_published_patterns_may_be_referenced(env: Env) -> None:
    sid = env.spec()
    for state in ("test", "active"):
        env.specs.update(sid, {"lifecycleStatus": state})
    draft = env.pattern(spec_id=sid)["id"]
    assert (
        err(lambda: env.specs.attach_pattern(sid, draft)).reason
        == "InvalidPatternReference"
    )
    pub = env.pattern(spec_id=sid)["id"]
    env.publish(pub)
    assert env.specs.attach_pattern(sid, pub)["fulfillable"] is True


def test_delete_rules(env: Env) -> None:
    pid = env.pattern()["id"]
    env.patterns.delete(pid)
    assert err(lambda: env.patterns.get(pid)).kind is TmfErrorKind.NOT_FOUND
    pub = env.publish(env.pattern()["id"])["id"]
    assert (
        err(lambda: env.patterns.delete(pub)).reason == "StateConflict"
    )  # published never deleted
    assert err(lambda: env.patterns.delete("nope")).kind is TmfErrorKind.NOT_FOUND


def test_list_excludes_steps_unless_selected(env: Env) -> None:
    sid = env.spec()
    env.pattern(spec_id=sid)
    env.pattern(spec_id=sid)
    total, items = env.patterns.list(offset=0, limit=10, spec_id=sid)
    assert total == 2 and all("steps" not in i and "stepCount" in i for i in items)
    assert all(
        "steps" in i
        for i in env.patterns.list(offset=0, limit=10, include_steps=True)[1]
    )
    assert env.patterns.list(offset=0, limit=10, lifecycle_status="published")[0] == 0
    assert (
        err(lambda: env.patterns.list(offset=0, limit=1, lifecycle_status="x")).reason
        == "InvalidInput"
    )
    assert (
        err(lambda: env.patterns.list(offset=0, limit=1, spec_id="x")).reason
        == "InvalidInput"
    )


# -- dry run ---------------------------------------------------------------------------------------------------------


def test_dry_run_returns_a_plan_preview_and_records_the_hash(env: Env) -> None:
    pid = env.pattern(steps=copy.deepcopy(ACT1_PATTERN["steps"]))["id"]
    out = env.dry.run(pid, SAMPLE, "user-1")
    assert (
        out["itemCount"] == 12
        and out["patternVersionId"] == pid
        and out["dslVersion"] == "1.0"
    )
    assert out["contentSha256"] == env.store.patterns[pid]["content_sha256"]
    assert {i["itemId"] for i in out["items"]} >= {
        "secure-site@A",
        "secure-site@B",
        "secure-site@C",
    }
    go_live = next(i for i in out["items"] if i["itemId"] == "go-live")
    assert (
        go_live["ponr"] is True
        and go_live["timeout"] == "P5D"
        and go_live["jeopardyAfter"] == "P4D"
    )


def test_dry_run_has_no_side_effects_on_the_store(env: Env) -> None:
    pid = env.pattern()["id"]
    before_events = list(env.sink.events)
    before = env.store.snapshot()
    env.dry.run(pid, SAMPLE, "u")
    assert env.sink.events == before_events
    assert env.store.writes[len(before[3]) :] == ["record_dry_run"]
    assert (
        env.store.patterns[pid]["content"] == before[1][pid]["content"]
    )  # content unchanged


def test_dry_run_service_has_no_outbox_publisher_or_client_dependency() -> None:
    params = list(inspect.signature(DryRunService.__init__).parameters)
    assert params == ["self", "repository", "known_systems"]
    assert "sink" not in inspect.signature(DryRunService.__init__).parameters


def test_dry_run_sql_is_one_upsert_and_no_outbox_insert() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pid = str(uuid.uuid4())
    canonical = {"dslVersion": "1.0", "steps": [step()]}
    from galaxy_fulfillment_dsl.canonical import canonical_document

    content, digest = canonical_document(canonical)
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id",
          [(pid, str(uuid.uuid4()), 1, None, None, "test", "1.0", 1, content, digest, 0, now, now)])  # fmt: skip
    svc = DryRunService(repo.Repository(Provider(db)), KNOWN)
    svc.run(pid, SAMPLE, "user-1")
    inserts = [s for s in db.sql() if s.startswith("INSERT")]
    assert len(inserts) == 1 and "service_catalog_dry_run" in inserts[0]
    assert not [s for s in db.sql() if "outbox" in s]
    assert len(db.writes()) == 2  # the upsert and its prune, nothing else


def test_dry_run_rejections_record_nothing(env: Env) -> None:
    pid = env.pattern(steps=copy.deepcopy(ACT1_PATTERN["steps"]))["id"]
    base = SAMPLE["sampleOrderItem"]

    def sample(**kw: Any) -> dict[str, Any]:
        return {"sampleOrderItem": {**base, **kw}}

    for bad in (
        sample(sites=[]),
        sample(
            sites=["a"]
        ),  # sites are {id, name?} objects  # fan-out with an empty site list
        sample(sites=[{"id": "a"}, {"id": "a"}]),
        sample(sites=[{"id": []}]),  # non-string site id → 400, not 500 (m-0140)
        sample(sites=[{"id": 5}]),
        sample(sites=[{"id": f"s{i}"} for i in range(101)]),
        sample(productSpecificationVersionId="ps-1"),
        sample(characteristics={"x": [1]}),
        sample(extra=1),
        {"sampleOrderItem": "no"},
        {},
        {"sampleOrderItem": base, "other": 1},
    ):
        assert err(lambda bad=bad: env.dry.run(pid, bad, "u")).reason == "InvalidSample"
    assert env.store.dry_runs == set()
    assert (
        err(lambda: env.dry.run(str(uuid.uuid4()), SAMPLE, "u")).kind
        is TmfErrorKind.NOT_FOUND
    )
    assert err(lambda: env.dry.run("nope", SAMPLE, "u")).kind is TmfErrorKind.NOT_FOUND


def test_dry_run_of_a_retired_pattern_is_refused(env: Env) -> None:
    pid = env.pattern()["id"]
    env.publish(pid)
    env.patterns.update(pid, {"lifecycleStatus": "retired"})
    assert err(lambda: env.dry.run(pid, SAMPLE, "u")).reason == "StateConflict"


def test_dry_run_revalidates_against_the_current_known_systems(env: Env) -> None:
    pid = env.pattern()["id"]
    narrowed = DryRunService(
        env.dry._repo, ConfigKnownSystems.from_env({"GALAXY_KNOWN_SYSTEMS": "nrm"})
    )
    e = err(lambda: narrowed.run(pid, SAMPLE, "u"))
    assert isinstance(e, PatternInvalidError) and e.issues[0].code == "UnknownSystem"
    assert env.store.dry_runs == set()


# -- capability-target call steps (add-capability-registry, task 1.5) ------------------------


def capability_step(step_id: str = "activate", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": step_id, "kind": "callSystem", "capability": "activateService",
        "dependsOn": [], "timeout": "P10D", "jeopardyAfter": "P7D", "ponr": True,
        "retryPolicy": {"maxAttempts": 5, "initialInterval": "PT30S",
                        "backoffCoefficient": 2, "maxInterval": "PT15M"},
    }  # fmt: skip
    return {**base, **kw}


def test_capability_target_pattern_stores_with_dsl_version_1_0(env: Env) -> None:
    created = env.patterns.create(
        {
            "serviceSpecification": {"id": env.spec()},
            "steps": [
                capability_step(mappingId="map-activate", parameters={"region": "US"})
            ],
        }
    )
    assert (
        created["lifecycleStatus"] == "draft"
        and created["dslVersion"] == "1.0"
        and created["stepCount"] == 1
    )
    resource, _ = env.patterns.get(created["id"])
    assert resource["dslVersion"] == "1.0"
    activate = resource["steps"][0]
    assert activate["kind"] == "callSystem"
    assert activate["capability"] == "activateService"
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


@pytest.mark.parametrize(
    "capability",
    ["ActivateService", "activate_service", "_activate", "1activate", "a" * 65],
)
def test_invalid_capability_name_is_rejected_naming_step_and_capability(
    env: Env, capability: str
) -> None:
    e = err(lambda: env.pattern(steps=[capability_step(capability=capability)]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("InvalidStep", "activate", "capability")
    ]
    assert "activate" in e.message and "capability" in e.message
    assert env.store.patterns == {}


@pytest.mark.parametrize(
    "field", ("capability", "system", "operation", "completionMode", "pollInterval")
)
def test_explicit_null_target_field_is_rejected_at_save(env: Env, field: str) -> None:
    e = err(lambda: env.pattern(steps=[capability_step(**{field: None})]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("InvalidStep", "activate", field)
    ]
    assert "activate" in e.message and field in e.message and "null" in e.message
    assert env.store.patterns == {}


def test_null_capability_alongside_system_target_is_rejected_as_null(env: Env) -> None:
    step = capability_step(
        capability=None,
        system="oso",
        operation="doIt",
        completionMode="callback",
    )
    e = err(lambda: env.pattern(steps=[step]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("InvalidStep", "activate", "capability")
    ]
    assert "ConflictingTarget" not in [i.code for i in e.issues]
    assert env.store.patterns == {}


def test_capability_alongside_system_operation_or_completion_mode_is_rejected(
    env: Env,
) -> None:
    e = err(lambda: env.pattern(steps=[step("activate", capability="activateService")]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("ConflictingTarget", "activate", "system"),
        ("ConflictingTarget", "activate", "operation"),
        ("ConflictingTarget", "activate", "completionMode"),
    ]
    assert env.store.patterns == {}


def test_capability_alongside_only_system_is_rejected(env: Env) -> None:
    only_system = capability_step()
    only_system["system"] = "oso"
    e = err(lambda: env.pattern(steps=[only_system]))
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("ConflictingTarget", "activate", "system")
    ]
    assert env.store.patterns == {}


def test_capability_alongside_only_poll_interval_is_rejected(env: Env) -> None:
    e = err(lambda: env.pattern(steps=[capability_step(pollInterval="PT30S")]))
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("ConflictingTarget", "activate", "pollInterval")
    ]
    assert env.store.patterns == {}


def test_call_step_with_neither_target_form_is_rejected(env: Env) -> None:
    neither = capability_step()
    del neither["capability"]
    e = err(lambda: env.pattern(steps=[neither]))
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("MissingField", "activate", "system"),
        ("MissingField", "activate", "operation"),
        ("MissingField", "activate", "completionMode"),
    ]
    assert env.store.patterns == {}


def test_system_target_call_step_without_operation_is_rejected(env: Env) -> None:
    bad = step("activate")
    del bad["operation"]
    e = err(lambda: env.pattern(steps=[bad]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("MissingField", "activate", "operation")
    ]
    assert env.store.patterns == {}


def test_unknown_system_validation_applies_only_to_the_system_target_form(
    env: Env,
) -> None:
    stored = env.pattern(steps=[capability_step()])
    assert stored["steps"][0]["capability"] == "activateService"
    e = err(lambda: env.pattern(steps=[step("activate", system="nosuchsystem")]))
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.step_id, i.field) for i in e.issues] == [
        ("UnknownSystem", "activate", "system")
    ]
    assert "nosuchsystem" in e.message and "activate" in e.message
    assert len(env.store.patterns) == 1


def test_unregistered_capability_is_accepted_at_save_test_dry_run_and_publish(
    env: Env,
) -> None:
    pid = env.pattern(steps=[capability_step(capability="teleportCustomer")])["id"]
    assert env.patterns.get(pid)[0]["steps"][0]["capability"] == "teleportCustomer"
    env.to_test(pid)
    preview = env.dry.run(pid, SAMPLE, "u")
    assert preview["items"][0]["capability"] == "teleportCustomer"
    published = env.patterns.update(pid, {"lifecycleStatus": "published"})
    assert published["lifecycleStatus"] == "published"
    assert published["steps"][0]["capability"] == "teleportCustomer"
    assert [e[2:] for e in env.sink.events if e[0] == "pattern"] == [
        ("draft", "test"),
        ("test", "published"),
    ]


def test_save_and_dry_run_make_no_hub_call(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def no_network(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        raise AssertionError("integration-hub contacted")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("socket.create_connection", no_network)
    monkeypatch.setenv("GALAXY_HUB_PUBLISH_URL", "http://127.0.0.1:9/hub")
    monkeypatch.setenv("GALAXY_HUB_URL", "http://127.0.0.1:9/hub")
    monkeypatch.setenv("GALAXY_PRODUCT_CATALOG_URL", "http://127.0.0.1:9/catalog")
    pid = env.pattern(steps=[capability_step()])["id"]
    preview = env.dry.run(pid, SAMPLE, "u")
    assert preview["items"][0]["capability"] == "activateService"
    assert env.sink.events == [] and attempts == []
    assert env.store.writes[-1] == "record_dry_run"


def test_dsl_version_1_1_is_rejected_naming_dsl_version(env: Env) -> None:
    e = err(
        lambda: env.patterns.create(
            {
                "serviceSpecification": {"id": env.spec()},
                "dslVersion": "1.1",
                "steps": [capability_step()],
            }
        )
    )
    assert isinstance(e, PatternInvalidError) and e.reason == "InvalidPattern"
    assert [(i.code, i.field) for i in e.issues] == [
        ("UnsupportedDslVersion", "dslVersion")
    ]
    assert "dslVersion" in e.message
    assert env.store.patterns == {}


def test_system_targeted_pattern_reads_and_dry_runs_unchanged(env: Env) -> None:
    steps = [
        step(
            "design", system="oso", operation="createDesign", completionMode="callback"
        )
    ]
    pid = env.pattern(steps=steps)["id"]
    env.to_test(pid)
    preview = env.dry.run(pid, SAMPLE, "u")
    design = next(i for i in preview["items"] if i["itemId"] == "design")
    assert (design["system"], design["operation"], design["completionMode"]) == (
        "oso",
        "createDesign",
        "callback",
    )
    assert all("capability" not in i for i in preview["items"])
    published = env.patterns.update(pid, {"lifecycleStatus": "published"})
    assert published["dslVersion"] == "1.0"
    step_design = published["steps"][0]
    assert (
        step_design["system"],
        step_design["operation"],
        step_design["completionMode"],
    ) == ("oso", "createDesign", "callback")
    assert "capability" not in step_design
    assert env.patterns.get(pid)[0] == published


def test_dry_run_previews_the_capability_target_unresolved(env: Env) -> None:
    prepare = step(
        "prepare", system="oso", operation="createDesign", completionMode="callback"
    )
    activate = capability_step()
    activate["dependsOn"] = ["prepare"]
    pid = env.pattern(steps=[prepare, activate])["id"]
    env.to_test(pid)
    before_events = list(env.sink.events)
    preview = env.dry.run(pid, SAMPLE, "u")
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
    assert env.sink.events == before_events and env.store.writes[-1] == "record_dry_run"
