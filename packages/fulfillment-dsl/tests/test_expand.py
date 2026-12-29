"""Task 3.5: the pure plan-preview expander (golden files + scenarios)."""

from __future__ import annotations

from typing import Any

import pytest
from helpers import act1, call, doc, retry, without
from hypothesis import given
from hypothesis import strategies as st

from galaxy_fulfillment_dsl.expand import InvalidSampleError, Sample, expand


def rows(preview: Any) -> list[tuple[str, str, str | None, list[str]]]:
    return [
        (i.item_id, i.role, i.compensates, list(i.depends_on)) for i in preview.items
    ]


GOLDEN_ONE_SITE = [
    ("design", "execute", None, []),
    ("activated", "execute", None, ["design"]),
    ("cancel-design", "compensate", "design", ["design"]),
    ("secure-site@A", "execute", None, ["activated"]),
    ("secure-sites", "execute", None, ["secure-site@A"]),
    ("go-live", "execute", None, ["secure-sites"]),
    ("notify", "execute", None, ["go-live"]),
    ("unsecure-site@A", "compensate", "secure-site@A", ["secure-site@A"]),
]

GOLDEN_THREE_SITES = [
    ("design", "execute", None, []),
    ("activated", "execute", None, ["design"]),
    ("cancel-design", "compensate", "design", ["design"]),
    ("secure-site@A", "execute", None, ["activated"]),
    ("secure-site@B", "execute", None, ["activated"]),
    ("secure-site@C", "execute", None, ["activated"]),
    (
        "secure-sites",
        "execute",
        None,
        ["secure-site@A", "secure-site@B", "secure-site@C"],
    ),
    ("go-live", "execute", None, ["secure-sites"]),
    ("notify", "execute", None, ["go-live"]),
    ("unsecure-site@A", "compensate", "secure-site@A", ["secure-site@A"]),
    ("unsecure-site@B", "compensate", "secure-site@B", ["secure-site@B"]),
    ("unsecure-site@C", "compensate", "secure-site@C", ["secure-site@C"]),
]


def test_golden_demo_pattern_one_and_three_sites() -> None:
    assert rows(expand(act1(), Sample.of(["A"]))) == GOLDEN_ONE_SITE
    three = expand(act1(), Sample.of(["A", "B", "C"]))
    assert three.item_count == 12
    assert rows(three) == GOLDEN_THREE_SITES


def test_dry_run_expands_fan_out_per_site_with_same_predecessors() -> None:
    preview = expand(act1(), Sample.of(["site-A", "site-B", "site-C"]))
    members = [i for i in preview.items if i.step_id == "secure-site"]
    assert [i.site_id for i in members] == ["site-A", "site-B", "site-C"]
    assert all(list(i.depends_on) == ["activated"] for i in members)


def test_join_item_carries_its_own_policies_and_no_site() -> None:
    join = next(
        i for i in expand(act1(), Sample.of(["A"])).items if i.item_id == "secure-sites"
    )
    assert (join.kind, join.site_id, join.timeout) == ("fanOut", None, "P10D")


def test_preview_marks_ponr_timers_and_jeopardy() -> None:
    steps = doc(call("activate", timeout="P10D", jeopardyAfter="P7D", ponr=True))
    item = expand(steps, Sample()).items[0]
    assert (item.ponr, item.timeout, item.jeopardy_after) == (True, "P10D", "P7D")
    out = item.to_dict()
    assert (
        out["ponr"] is True and out["jeopardyAfter"] == "P7D" and out["siteId"] is None
    )
    assert out["system"] == "oso" and out["retryPolicy"]["maxAttempts"] == 3
    other = expand(act1(), Sample.of(["A"])).items[0].to_dict()
    assert "jeopardyAfter" in other and other["role"] == "execute"
    timer = {**call("t"), "kind": "timer", "duration": "PT90S"}
    for k in ("system", "operation", "completionMode"):
        del timer[k]
    assert expand(doc(timer), Sample()).items[0].to_dict()["duration"] == "PT1M30S"


def test_to_dict_shape() -> None:
    d = expand(act1(), Sample.of(["A"])).to_dict()
    assert d["itemCount"] == 8 and d["items"][0]["itemId"] == "design"
    assert [i["compensates"] for i in d["items"]][2] == "design"


@pytest.mark.parametrize(
    "sites",
    [[], ["a", "a"], ["bad id"], ["x" * 65], [f"s{i}" for i in range(101)]],
)
def test_invalid_sample_is_rejected(sites: list[str]) -> None:
    with pytest.raises(InvalidSampleError):
        expand(act1(), Sample.of(sites))


def test_empty_sites_are_fine_without_fan_out() -> None:
    assert expand(doc(call("a")), Sample()).item_count == 1


def test_more_than_500_items_is_rejected() -> None:
    members = [call(f"m{i}") for i in range(6)]
    fan = {**call("f"), "kind": "fanOut", "repeats": [m["id"] for m in members]}
    for k in ("system", "operation", "completionMode"):
        del fan[k]
    big = doc(*members, fan)
    with pytest.raises(InvalidSampleError, match="500"):
        expand(big, Sample.of([f"s{i}" for i in range(90)]))


def test_cross_group_dependency_fans_in_to_all_sites() -> None:
    def fan(fid: str, repeats: list[str], **kw: Any) -> dict[str, Any]:
        s = {**call(fid), "kind": "fanOut", "repeats": repeats, **kw}
        for k in ("system", "operation", "completionMode"):
            del s[k]
        return s

    document = doc(
        call("m1"),
        fan("f1", ["m1"]),
        call("m2", dependsOn=["m1"]),
        fan("f2", ["m2"]),
        call("after", dependsOn=["m1"]),
    )
    # m2 is in group f2 and depends on m1 of group f1 -> invalid by validator, but the
    # plain outside step `after` referencing a member fans in to all sites:
    document["steps"] = [s for s in document["steps"] if s["id"] not in ("m2", "f2")]
    preview = expand(document, Sample.of(["A", "B"]))
    after = next(i for i in preview.items if i.item_id == "after")
    assert list(after.depends_on) == ["m1@A", "m1@B"]


def test_member_depending_within_group_stays_on_its_site() -> None:
    m2 = call("m2", dependsOn=["m1"])
    fan = {
        **call("f"),
        "kind": "fanOut",
        "repeats": ["m1", "m2"],
        "dependsOn": ["start"],
    }
    for k in ("system", "operation", "completionMode"):
        del fan[k]
    document = doc(call("start"), call("m1"), m2, fan)
    preview = expand(document, Sample.of(["A", "B"]))
    by_id = {i.item_id: i for i in preview.items}
    assert list(by_id["m2@B"].depends_on) == ["m1@B"]
    assert list(by_id["m1@A"].depends_on) == [
        "start"
    ]  # root member inherits the fan-out's deps
    assert list(by_id["f"].depends_on) == ["m2@A", "m2@B"]  # leaves only


def test_fan_out_with_only_compensation_members_keeps_its_own_dependencies() -> None:
    comp = {
        **call("u"),
        "kind": "compensation",
        "compensates": "a",
        "dependsOn": ["a"],
        "retryPolicy": retry(),
    }
    del comp["completionMode"]
    fan = {**call("f"), "kind": "fanOut", "repeats": ["u"], "dependsOn": ["a"]}
    for k in ("system", "operation", "completionMode"):
        del fan[k]
    # not a valid pattern (compensation target outside the group) but the expander is total
    preview = expand(doc(call("a"), comp, fan), Sample.of(["A"]))
    join = next(i for i in preview.items if i.item_id == "f")
    assert list(join.depends_on) == ["a"]


def test_dry_run_previews_capability_target_unresolved() -> None:
    activate = without(
        call(
            "activate",
            dependsOn=["prepare"],
            timeout="P10D",
            jeopardyAfter="P7D",
            ponr=True,
        ),
        "system",
        "operation",
        "completionMode",
    )
    activate["capability"] = "activateService"
    activate["mappingId"] = "map-activate"
    activate["parameters"] = {"region": "US"}
    document = doc(call("prepare", operation="createDesign"), activate)
    preview = expand(document, Sample())
    item = next(i for i in preview.items if i.item_id == "activate")
    assert list(item.depends_on) == ["prepare"]
    assert (item.ponr, item.timeout, item.jeopardy_after) == (True, "P10D", "P7D")
    assert item.attributes == {"capability": "activateService"}
    out = item.to_dict()
    assert out["capability"] == "activateService"
    for absent in (
        "adapterId",
        "routingRuleId",
        "system",
        "operation",
        "completionMode",
        "pollInterval",
        "systemId",
        "mappingId",
        "parameters",
    ):
        assert absent not in out


def test_system_target_preview_keeps_delivered_shape_without_capability() -> None:
    item = expand(doc(call("activate")), Sample()).items[0]
    assert item.attributes == {
        "system": "oso",
        "operation": "doIt",
        "completionMode": "callback",
    }
    assert "capability" not in item.to_dict()
    assert all(
        "capability" not in i.to_dict() for i in expand(act1(), Sample.of(["A"])).items
    )


@given(
    st.lists(
        st.sampled_from(["A", "B", "C", "D", "E"]), unique=True, min_size=1, max_size=5
    )
)
def test_expansion_is_deterministic_and_complete(sites: list[str]) -> None:
    first = expand(act1(), Sample.of(sites))
    assert first == expand(act1(), Sample.of(sites))
    assert first.item_count == 6 + 2 * len(sites)  # 6 plain items + 2 members per site
    position = {i.item_id: n for n, i in enumerate(first.items)}
    for item in first.items:
        assert all(position[d] < position[item.item_id] for d in item.depends_on)
