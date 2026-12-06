"""SpecService + known systems (task 3.7): scenario-level unit tests."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import MemStore, RecordingSink, install

from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.specs import SpecService, parse_characteristics


@pytest.fixture
def store() -> MemStore:
    return MemStore()


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def svc(
    monkeypatch: pytest.MonkeyPatch, store: MemStore, sink: RecordingSink
) -> Iterator[SpecService]:
    yield SpecService(install(monkeypatch, store), sink=sink)


def make(svc: SpecService, **kw: Any) -> dict[str, Any]:
    body = {"name": "Managed SD-WAN Site", "serviceRole": "CFS", **kw}
    return svc.create(body)


def promote(svc: SpecService, spec_id: str, *states: str) -> None:
    for state in states:
        svc.update(spec_id, {"lifecycleStatus": state})


def err(call: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as ei:
        call()
    return ei.value


# -- creation ------------------------------------------------------------------------


def test_create_a_customer_facing_specification(svc: SpecService) -> None:
    spec = make(svc, description="d")
    assert (spec["serviceRole"], spec["lifecycleStatus"], spec["version"]) == (
        "CFS",
        "draft",
        1,
    )
    assert spec["fulfillable"] is False and "fulfillmentPatternRef" not in spec
    assert spec["familyName"] == "Managed SD-WAN Site" and spec["description"] == "d"
    assert svc.get(spec["id"]) == spec


def test_new_version_numbers_and_explicit_conflict(svc: SpecService) -> None:
    v1 = make(svc)
    v2 = make(svc)
    assert (v1["version"], v2["version"]) == (1, 2)
    assert (
        v1["id"] != v2["id"] and svc.get(v1["id"])["version"] == 1
    )  # old version untouched
    assert make(svc, version=7)["version"] == 7
    e = err(lambda: make(svc, version=2))
    assert (e.kind, e.reason) == (TmfErrorKind.STATE_CONFLICT, "AlreadyProcessed")
    other = make(svc, familyName="Other family", name="x")
    assert other["version"] == 1 and other["familyName"] == "Other family"


@pytest.mark.parametrize(
    "body",
    [
        {"serviceRole": "CFS"},
        {"name": "", "serviceRole": "CFS"},
        {"name": "n", "serviceRole": "XFS"},
        {"name": "n"},
        {"name": "n", "serviceRole": "CFS", "lifecycleStatus": "active"},
        {"name": "n", "serviceRole": "CFS", "id": "x"},
        {"name": "n", "serviceRole": "CFS", "fulfillmentPatternRef": {"id": "x"}},
        {"name": "n", "serviceRole": "CFS", "version": 0},
        {"name": "n", "serviceRole": "CFS", "version": True},
        {"name": "n" * 201, "serviceRole": "CFS"},
        {"name": "n", "serviceRole": "CFS", "familyName": "!!!"},
        "not-an-object",
    ],
)
def test_invalid_create_payloads_create_nothing(
    svc: SpecService, store: MemStore, body: Any
) -> None:
    assert err(lambda: svc.create(body)).reason == "InvalidInput"
    assert store.specs == {}


# -- characteristics ---------------------------------------------------------------------


def test_characteristic_with_constraints_is_stored_and_read_back(
    svc: SpecService,
) -> None:
    chars = [{"name": "bandwidthMbps", "valueType": "integer", "required": True,
              "constraints": {"minValue": 10, "maxValue": 1000}}]  # fmt: skip
    spec = make(svc, characteristics=chars)
    assert svc.get(spec["id"])["characteristics"] == chars


def test_contradictory_range_is_rejected_and_nothing_created(
    svc: SpecService, store: MemStore
) -> None:
    chars = [
        {
            "name": "bw",
            "valueType": "integer",
            "constraints": {"minValue": 100, "maxValue": 10},
        }
    ]
    e = err(lambda: make(svc, characteristics=chars))
    assert e.reason == "InvalidInput" and "bw" in (e.message or "")
    assert store.specs == {}


@pytest.mark.parametrize(
    "chars",
    [
        [
            {"name": "s", "valueType": "string", "constraints": {"minValue": 1}}
        ],  # bound on string
        [{"name": "b", "valueType": "boolean", "constraints": {"maxValue": 1}}],
        [
            {
                "name": "n",
                "valueType": "integer",
                "constraints": {"allowedValues": ["x"]},
            }
        ],
        [
            {
                "name": "n",
                "valueType": "integer",
                "constraints": {"allowedValues": [1.5]},
            }
        ],
        [{"name": "n", "valueType": "integer", "constraints": {"allowedValues": []}}],
        [
            {
                "name": "n",
                "valueType": "string",
                "constraints": {"allowedValues": [True]},
            }
        ],
        [{"name": "n", "valueType": "weird"}],
        [{"name": "1bad", "valueType": "string"}],
        [{"name": "a", "valueType": "string"}, {"name": "a", "valueType": "string"}],
        [{"name": "n", "valueType": "integer", "required": "yes"}],
        [{"name": "n", "valueType": "integer", "constraints": {"minValue": "1"}}],
        [{"name": "n", "valueType": "integer", "constraints": {"surprise": 1}}],
        [{"name": "n", "valueType": "integer", "extra": 1}],
        [{"name": f"c{i}", "valueType": "string"} for i in range(101)],
        "nope",
    ],
)
def test_invalid_characteristics(chars: Any) -> None:
    with pytest.raises(TmfApiError) as ei:
        parse_characteristics(chars)
    assert ei.value.reason == "InvalidInput"


def test_valid_typed_allowed_values_and_decimal_bounds() -> None:
    out = parse_characteristics(
        [
            {
                "name": "tier",
                "valueType": "string",
                "constraints": {"allowedValues": ["g", "s"]},
            },
            {
                "name": "ratio",
                "valueType": "decimal",
                "constraints": {"minValue": 0.5, "maxValue": 1.5},
            },
            {"name": "on", "valueType": "boolean", "required": True},
        ]
    )
    assert [c["name"] for c in out] == ["tier", "ratio", "on"] and out[2][
        "required"
    ] is True


# -- lifecycle -----------------------------------------------------------------------------


def test_valid_lifecycle_progression_and_events(
    svc: SpecService, sink: RecordingSink
) -> None:
    spec = make(svc)
    for current, target in (
        ("draft", "test"),
        ("test", "active"),
        ("active", "retired"),
    ):
        assert (
            svc.update(spec["id"], {"lifecycleStatus": target})["lifecycleStatus"]
            == target
        )
        assert sink.events[-1] == ("spec", spec["id"], current, target)
    assert len(sink.events) == 3


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ((), "active"),  # skip
        ((), "retired"),
        ((), "draft"),  # same state
        (("test",), "draft"),  # backward
        (("test", "active"), "test"),
        (("test", "active"), "active"),
        (("test", "active", "retired"), "active"),  # retired cannot be reactivated
        (("test", "active", "retired"), "draft"),
    ],
)
def test_invalid_transitions_are_409_and_publish_nothing(
    svc: SpecService, sink: RecordingSink, path: tuple[str, ...], target: str
) -> None:
    spec = make(svc)
    promote(svc, spec["id"], *path)
    before = len(sink.events)
    state = svc.get(spec["id"])["lifecycleStatus"]
    e = err(lambda: svc.update(spec["id"], {"lifecycleStatus": target}))
    assert (e.kind, e.reason) == (
        TmfApiError(TmfErrorKind.STATE_CONFLICT).kind,
        "StateConflict",
    )
    assert f"{state} → {target}" in (e.message or "")
    assert (
        svc.get(spec["id"])["lifecycleStatus"] == state and len(sink.events) == before
    )


def test_partial_update_via_merge_patch_changes_only_the_description(
    svc: SpecService,
) -> None:
    spec = make(svc, description="old")
    updated = svc.update(spec["id"], {"description": "new"})
    assert updated["description"] == "new" and updated["name"] == spec["name"]
    assert updated["serviceRole"] == "CFS" and updated["version"] == 1
    assert svc.update(spec["id"], {}) == svc.get(spec["id"])  # empty patch is a no-op


@pytest.mark.parametrize(
    "patch",
    [
        {"serviceRole": "RFS"},
        {"id": "x"},
        {"version": 2},
        {"familyName": "x"},
        {"fulfillable": True},
        {"fulfillmentPatternRef": {"id": "x"}},
        {"description": None},
        {"lifecycleStatus": "bogus"},
        {"name": ""},
        {"characteristics": "no"},
    ],
)
@pytest.mark.parametrize("path", [(), ("test", "active", "retired")])
def test_patch_allow_list_beats_state_checks_in_every_state(
    svc: SpecService, patch: dict[str, Any], path: tuple[str, ...]
) -> None:
    spec = make(svc)
    promote(svc, spec["id"], *path)
    assert (
        err(lambda: svc.update(spec["id"], patch)).reason == "InvalidInput"
    )  # 400, never 409


def test_editing_an_active_version_is_refused_and_leaves_it_unchanged(
    svc: SpecService,
) -> None:
    spec = make(svc, characteristics=[{"name": "a", "valueType": "string"}])
    promote(svc, spec["id"], "test", "active")
    before = svc.get(spec["id"])
    e = err(
        lambda: svc.update(
            spec["id"], {"characteristics": [{"name": "b", "valueType": "string"}]}
        )
    )
    assert e.reason == "StateConflict" and "new draft version" in (e.message or "")
    assert svc.get(spec["id"]) == before
    assert (
        err(
            lambda: svc.update(
                spec["id"], {"name": "renamed", "lifecycleStatus": "retired"}
            )
        ).reason
        == "StateConflict"
    )
    assert svc.get(spec["id"]) == before  # nothing applied


def test_draft_and_test_content_is_editable(svc: SpecService) -> None:
    spec = make(svc)
    assert svc.update(spec["id"], {"name": "n2"})["name"] == "n2"
    promote(svc, spec["id"], "test")
    assert svc.update(
        spec["id"], {"characteristics": [{"name": "x", "valueType": "boolean"}]}
    )["characteristics"]


def test_edit_and_transition_in_one_patch(
    svc: SpecService, sink: RecordingSink
) -> None:
    spec = make(svc)
    out = svc.update(spec["id"], {"name": "both", "lifecycleStatus": "test"})
    assert (out["name"], out["lifecycleStatus"]) == ("both", "test") and len(
        sink.events
    ) == 1


# -- retire / delete guards --------------------------------------------------------------------


def test_retiring_a_specification_used_by_an_active_rule_is_refused(
    svc: SpecService, store: MemStore
) -> None:
    spec = make(svc)
    promote(svc, spec["id"], "test", "active")
    rule_id = store.add_rule("active", spec["id"])
    e = err(lambda: svc.update(spec["id"], {"lifecycleStatus": "retired"}))
    assert e.reason == "StateConflict" and rule_id in (e.message or "")
    assert svc.get(spec["id"])["lifecycleStatus"] == "active"
    store.rules.clear()
    store.add_rule("draft", spec["id"])  # a draft rule does not block retirement
    assert (
        svc.update(spec["id"], {"lifecycleStatus": "retired"})["lifecycleStatus"]
        == "retired"
    )


def test_deleting_an_unreferenced_draft_succeeds(
    svc: SpecService, store: MemStore
) -> None:
    spec = make(svc)
    svc.delete(spec["id"])
    assert store.specs == {}
    assert err(lambda: svc.get(spec["id"])).kind is TmfErrorKind.NOT_FOUND


def test_delete_guards_name_the_referrer(svc: SpecService, store: MemStore) -> None:
    active = make(svc)
    promote(svc, active["id"], "test", "active")
    assert err(lambda: svc.delete(active["id"])).reason == "StateConflict"
    draft = make(svc)
    rule_id = store.add_rule("draft", draft["id"])
    assert rule_id in (err(lambda: svc.delete(draft["id"])).message or "")
    store.rules.clear()
    pattern = store.create_pattern(None, spec_id=draft["id"], name=None, description=None,
                                   dsl_version="1.0", step_count=1, content={}, content_sha256="a" * 64)  # fmt: skip
    assert pattern["id"] in (err(lambda: svc.delete(draft["id"])).message or "")


# -- pattern pointer -----------------------------------------------------------------------------


def _published_pattern(store: MemStore, spec_id: str, status: str = "published") -> str:
    p = store.create_pattern(None, spec_id=spec_id, name=None, description=None, dsl_version="1.0",
                             step_count=1, content={}, content_sha256="a" * 64)  # fmt: skip
    store.patterns[p["id"]]["lifecycle_status"] = status
    return str(p["id"])


def test_attaching_a_published_pattern_makes_the_specification_fulfillable(
    svc: SpecService, store: MemStore, sink: RecordingSink
) -> None:
    spec = make(svc)
    promote(svc, spec["id"], "test", "active")
    pid = _published_pattern(store, spec["id"])
    before = len(sink.events)
    out = svc.attach_pattern(spec["id"], pid)
    assert out["fulfillable"] is True and out["fulfillmentPatternRef"] == {"id": pid}
    assert len(sink.events) == before  # attach publishes no event
    assert svc.detach_pattern(spec["id"])["fulfillable"] is False


def test_specification_without_a_pattern_is_not_fulfillable(svc: SpecService) -> None:
    spec = make(svc)
    promote(svc, spec["id"], "test", "active")
    assert svc.get(spec["id"])["fulfillable"] is False


@pytest.mark.parametrize(
    ("status", "same_spec", "reason"),
    [("draft", True, "InvalidPatternReference"), ("test", True, "InvalidPatternReference"),
     ("retired", True, "InvalidPatternReference"), ("published", False, "InvalidPatternReference")],
)  # fmt: skip
def test_attach_rejections(
    svc: SpecService, store: MemStore, status: str, same_spec: bool, reason: str
) -> None:
    spec = make(svc)
    other = make(svc, name="other", familyName="other")
    promote(svc, spec["id"], "test", "active")
    pid = _published_pattern(store, spec["id"] if same_spec else other["id"], status)
    assert err(lambda: svc.attach_pattern(spec["id"], pid)).reason == reason
    assert svc.get(spec["id"])["fulfillable"] is False


def test_attach_requires_active_spec_and_a_real_pattern_id(
    svc: SpecService, store: MemStore
) -> None:
    spec = make(svc)
    pid = _published_pattern(store, spec["id"])
    assert err(lambda: svc.attach_pattern(spec["id"], pid)).reason == "StateConflict"
    assert (
        err(lambda: svc.attach_pattern(spec["id"], "not-a-uuid")).reason
        == "UnknownReference"
    )
    assert (
        err(lambda: svc.attach_pattern("not-a-uuid", pid)).kind
        is TmfErrorKind.NOT_FOUND
    )


# -- queries ----------------------------------------------------------------------------------------


def test_list_filters_and_validation(svc: SpecService) -> None:
    a = make(svc, name="A", familyName="Fam A")
    make(svc, name="B", serviceRole="RFS", familyName="Fam B")
    promote(svc, a["id"], "test")
    assert svc.list(offset=0, limit=10)[0] == 2
    assert [s["name"] for s in svc.list(offset=0, limit=10, service_role="RFS")[1]] == [
        "B"
    ]
    assert [
        s["name"] for s in svc.list(offset=0, limit=10, lifecycle_status="test")[1]
    ] == ["A"]
    assert [
        s["name"] for s in svc.list(offset=0, limit=10, family_name="fam a")[1]
    ] == ["A"]
    assert (
        svc.list(offset=1, limit=1)[0] == 2 and len(svc.list(offset=1, limit=1)[1]) == 1
    )
    assert (
        err(lambda: svc.list(offset=0, limit=1, lifecycle_status="x")).reason
        == "InvalidInput"
    )
    assert (
        err(lambda: svc.list(offset=0, limit=1, service_role="x")).reason
        == "InvalidInput"
    )


def test_non_uuid_ids_are_not_found(svc: SpecService) -> None:
    for call in (
        lambda: svc.get("x"),
        lambda: svc.update("x", {}),
        lambda: svc.delete("x"),
    ):
        assert err(call).kind is TmfErrorKind.NOT_FOUND


# -- known systems ---------------------------------------------------------------------------------------


def test_known_systems_from_env() -> None:
    default = ConfigKnownSystems.from_env({})
    assert all(
        default.contains(s) for s in ("cosmos", "oso", "nrm", "cpq")
    ) and not default.contains("x")
    custom = ConfigKnownSystems.from_env({"GALAXY_KNOWN_SYSTEMS": " a1, b-2 ,,"})
    assert (
        custom.contains("a1")
        and custom.contains("b-2")
        and not custom.contains("cosmos")
    )
    with pytest.raises(ValueError, match="invalid system id"):
        ConfigKnownSystems.from_env({"GALAXY_KNOWN_SYSTEMS": "ok,Bad_Id"})


def test_known_systems_reads_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_KNOWN_SYSTEMS", "zeta")
    assert ConfigKnownSystems.from_env().contains("zeta")
