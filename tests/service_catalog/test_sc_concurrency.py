"""Concurrency tests CT-1..CT-7 (tasks 7.3 and 7.4; design › Concurrency; threat-model T2/T3/D2).

The real router, services and repository SQL run over a throw-away PostgreSQL at
REPEATABLE READ (snapshot isolation, first-writer-wins -> SQLSTATE 40001, the closest
local analogue of Aurora DSQL OCC). Named interleave points (``Gate`` / ``Pause``)
hold threads at a SQL fragment so each race is deterministic.

Mutation checks prove the guards are load-bearing: the same race with the guard write
removed MUST violate the invariant (so the passing test is not vacuous).
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
import sc_harness as h
from sc_harness import Api, Gate, Pause, run_threads
from sc_ops import (
    PATTERNS,
    activate_rule,
    create_pattern,
    create_rule,
    dry_run,
    new_psv,
    publish_pattern,
    set_pattern_state,
    step,
)

from service_catalog import repository

HEAD = "service_catalog_rule_head"


def _bg(results: dict[str, Any], name: str, fn: Any) -> threading.Thread:
    t = threading.Thread(target=lambda: results.update({name: fn()}), name=name)
    t.start()
    return t


def _rule_rows(api: Api, psv: str) -> list[tuple[Any, ...]]:
    return api.cluster.query(
        "SELECT id, lifecycle_status, version_number FROM service_catalog_rule "
        "WHERE product_spec_id = %s ORDER BY version_number",
        (psv,),
    )


def _head(api: Api, psv: str) -> Any:
    rows = api.cluster.query(
        "SELECT active_rule_id FROM service_catalog_rule_head WHERE product_spec_id = %s",
        (psv,),
    )
    return str(rows[0][0]) if rows and rows[0][0] is not None else None


def _two_rules(api: Api) -> tuple[str, str, str]:
    """Two draft rules of one product spec version with DISJOINT targets (so the only
    row they share is the guard row - the point of G1)."""
    psv = new_psv(api)
    r1 = str(create_rule(api, psv, [api.make_spec()])["id"])
    r2 = str(create_rule(api, psv, [api.make_spec()])["id"])
    return psv, r1, r2


def _rule_events(api: Api) -> list[dict[str, Any]]:
    return [e for e in api.outbox() if e["event_type"] == "DecompositionRuleStateChangeEvent"]


def _spec_state(api: Api, sid: str) -> str:
    return str(
        api.cluster.query("SELECT lifecycle_status FROM service_catalog_spec WHERE id=%s", (sid,))[0][0]
    )


def _pattern_state(api: Api, pid: str) -> str:
    return str(
        api.cluster.query("SELECT lifecycle_status FROM service_catalog_pattern WHERE id=%s", (pid,))[0][0]
    )


# --------------------------------------------------------------------------------------
# CT-1  two rule activations of one product spec version
# --------------------------------------------------------------------------------------


def test_ct1__two_activations__exactly_one_active_row_one_head_events_once(api: Api) -> None:
    psv, r1, r2 = _two_rules(api)
    with Gate(HEAD, parties=2):
        out = run_threads(a=lambda: activate_rule(api, r1), b=lambda: activate_rule(api, r2))
    assert all(not isinstance(v, BaseException) for v in out.values()), out
    assert sorted(v[0] for v in out.values()) == [200, 200]  # loser retried on 40001 and won second

    rows = _rule_rows(api, psv)
    active = [r for r in rows if r[1] == "active"]
    assert len(active) == 1, rows  # exactly one active row
    assert _head(api, psv) == str(active[0][0])  # head points at it

    # events exactly once per (rule, state): activated(first) + retired(first) + activated(second)
    events = [
        (e["aggregate_id"], e["payload"]["data"]["event"]["decompositionRule"]["lifecycleStatus"])
        for e in _rule_events(api)
    ]
    assert len(events) == len(set(events)), events
    assert sorted(s for _, s in events) == ["active", "active", "retired"]
    assert all(e["published"] for e in _rule_events(api))
    assert len([p for p in api.published if p["type"].endswith("DecompositionRuleStateChangeEvent")]) == 3


def test_ct1__mutation_check__without_the_rule_head_write_two_rules_end_up_active(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing the guard-row writes (G1) breaks the invariant: the guard is load-bearing."""
    monkeypatch.setattr(
        repository,
        "_UPSERT_HEAD",
        "SELECT active_rule_id FROM service_catalog_rule_head "
        "WHERE product_spec_id = %s AND environment = %s",
    )
    monkeypatch.setattr(repository, "_SET_HEAD", "SELECT %s, %s, %s")
    psv, r1, r2 = _two_rules(api)
    with Gate("UPDATE service_catalog_rule SET lifecycle_status", parties=2):
        out = run_threads(a=lambda: activate_rule(api, r1), b=lambda: activate_rule(api, r2))
    assert all(not isinstance(v, BaseException) for v in out.values()), out
    active = [r for r in _rule_rows(api, psv) if r[1] == "active"]
    assert len(active) == 2, "mutation must violate the one-active-rule invariant (write skew)"


# --------------------------------------------------------------------------------------
# CT-2  rule activation || service specification retire
# --------------------------------------------------------------------------------------


def test_ct2__retire_wins__activation_refused_never_active_rule_on_retired_spec(api: Api) -> None:
    spec = api.make_spec()
    psv = new_psv(api)
    rid = str(create_rule(api, psv, [spec])["id"])
    results: dict[str, Any] = {}
    # activation paused after its reads, before the G2 guard write on the target spec
    with Pause("act", "UPDATE service_catalog_spec SET row_version") as pause:
        t = _bg(results, "act", lambda: activate_rule(api, rid))
        assert pause.reached.wait(20)
        assert api.call("PATCH", f"serviceSpecification/{spec}", {"lifecycleStatus": "retired"})[0] == 200
        pause.release()
        t.join(30)
    status, body, _ = results["act"]
    assert status == 400 and body["reason"] == "ReferenceNotActive", body
    assert _spec_state(api, spec) == "retired"
    assert [r[1] for r in _rule_rows(api, psv)] == ["draft"]
    assert _rule_events(api) == []


def test_ct2__activation_wins__retire_refused_409(api: Api) -> None:
    spec = api.make_spec()
    psv = new_psv(api)
    rid = str(create_rule(api, psv, [spec])["id"])
    results: dict[str, Any] = {}
    # retire paused after its (empty) referrer check, before it writes the spec state
    with Pause("ret", "UPDATE service_catalog_spec SET lifecycle_status") as pause:
        t = _bg(
            results, "ret",
            lambda: api.call("PATCH", f"serviceSpecification/{spec}", {"lifecycleStatus": "retired"}),
        )  # fmt: skip
        assert pause.reached.wait(20)
        assert activate_rule(api, rid)[0] == 200
        pause.release()
        t.join(30)
    status, body, _ = results["ret"]
    assert status == 409, body
    assert _spec_state(api, spec) == "active"
    assert [r[1] for r in _rule_rows(api, psv)] == ["active"]


# --------------------------------------------------------------------------------------
# CT-3  attach pattern || pattern retire
# --------------------------------------------------------------------------------------


def _published_pattern_on_active_spec(api: Api) -> tuple[str, str]:
    spec = api.make_spec()
    return spec, publish_pattern(api, spec)


def _ptr(api: Api, spec: str) -> Any:
    return api.cluster.query("SELECT fulfillment_pattern_id FROM service_catalog_spec WHERE id=%s", (spec,))[0][0]


def test_ct3__attach_wins__retire_refused_pattern_stays_referenced(api: Api) -> None:
    spec, pid = _published_pattern_on_active_spec(api)
    results: dict[str, Any] = {}
    with Pause("ret", "UPDATE service_catalog_pattern SET lifecycle_status") as pause:
        t = _bg(results, "ret", lambda: set_pattern_state(api, pid, "retired"))
        assert pause.reached.wait(20)  # retire has passed its (empty) referrer check
        s, b, _ = api.call("PUT", f"serviceSpecification/{spec}/fulfillmentPatternRef", {"id": pid})
        assert s == 200, b
        pause.release()
        t.join(30)
    status, body, _ = results["ret"]
    assert status == 409, body
    assert str(_ptr(api, spec)) == pid
    assert _pattern_state(api, pid) == "published"  # never a retired pattern behind an attached pointer


def test_ct3__retire_wins__attach_refused(api: Api) -> None:
    spec, pid = _published_pattern_on_active_spec(api)
    results: dict[str, Any] = {}
    with Pause("att", "UPDATE service_catalog_pattern SET row_version") as pause:
        t = _bg(
            results, "att",
            lambda: api.call("PUT", f"serviceSpecification/{spec}/fulfillmentPatternRef", {"id": pid}),
        )  # fmt: skip
        assert pause.reached.wait(20)  # attach read the pattern as published
        assert set_pattern_state(api, pid, "retired")[0] == 200
        pause.release()
        t.join(30)
    status, body, _ = results["att"]
    assert status in (400, 409), body  # re-read after the conflict: no longer published
    assert _ptr(api, spec) is None


# --------------------------------------------------------------------------------------
# CT-4  concurrent version creation of one family
# --------------------------------------------------------------------------------------


def test_ct4__concurrent_new_versions__distinct_consecutive_numbers(api: Api) -> None:
    api.make_spec(name="Family Alpha", state="draft")  # version 1
    body = {"name": "Family Alpha", "serviceRole": "CFS"}
    with Gate("INSERT INTO service_catalog_spec ", parties=2, unique_as_occ=True):
        out = run_threads(
            a=lambda: api.call("POST", "serviceSpecification", body),
            b=lambda: api.call("POST", "serviceSpecification", body),
        )
    assert [out[k][0] for k in ("a", "b")] == [201, 201], out
    versions = sorted(v for (v,) in api.cluster.query("SELECT version_number FROM service_catalog_spec"))
    assert versions == [1, 2, 3]


# --------------------------------------------------------------------------------------
# CT-5  publish || content PATCH
# --------------------------------------------------------------------------------------


def _published_hash_has_dry_run(api: Api, pid: str) -> bool:
    row = api.cluster.query(
        "SELECT lifecycle_status, content_sha256 FROM service_catalog_pattern WHERE id=%s", (pid,)
    )[0]
    if row[0] != "published":
        return True
    return bool(
        api.cluster.query(
            "SELECT 1 FROM service_catalog_dry_run WHERE pattern_id=%s AND content_sha256=%s",
            (pid, row[1]),
        )
    )


def _tested_pattern(api: Api) -> str:
    spec = api.make_spec()
    pid = str(create_pattern(api, spec)["id"])
    assert set_pattern_state(api, pid, "test")[0] == 200
    assert dry_run(api, pid)[0] == 200
    return pid


def test_ct5__edit_commits_first__publish_conflicts_then_409_dry_run_required(api: Api) -> None:
    pid = _tested_pattern(api)
    results: dict[str, Any] = {}
    with Pause("pub", "UPDATE service_catalog_pattern SET lifecycle_status") as pause:
        t = _bg(results, "pub", lambda: set_pattern_state(api, pid, "published"))
        assert pause.reached.wait(20)  # publish passed the dry-run gate on the OLD hash
        s, b, _ = api.call("PATCH", f"{PATTERNS}/{pid}", {"steps": [step("a", operation="changed")]})
        assert s == 200, b
        pause.release()
        t.join(30)
    status, body, _ = results["pub"]
    assert status == 409 and body["reason"] == "DryRunRequired", body
    assert _pattern_state(api, pid) == "test"
    assert _published_hash_has_dry_run(api, pid)


def test_ct5__publish_commits_first__edit_refused_published_hash_keeps_its_dry_run(api: Api) -> None:
    pid = _tested_pattern(api)
    results: dict[str, Any] = {}
    with Pause("edit", "UPDATE service_catalog_pattern SET name") as pause:
        t = _bg(
            results, "edit",
            lambda: api.call("PATCH", f"{PATTERNS}/{pid}", {"steps": [step("a", operation="changed")]}),
        )  # fmt: skip
        assert pause.reached.wait(20)
        assert set_pattern_state(api, pid, "published")[0] == 200
        pause.release()
        t.join(30)
    status, body, _ = results["edit"]
    assert status == 409, body  # immutable once published
    assert _published_hash_has_dry_run(api, pid)
    assert _pattern_state(api, pid) == "published"


# --------------------------------------------------------------------------------------
# CT-6  40001 on every attempt -> 503, nothing committed, no event
# --------------------------------------------------------------------------------------


def test_ct6__conflict_on_every_attempt__503_service_unavailable_no_row_no_event(api: Api) -> None:
    sid = api.make_spec(state="test")
    before = api.outbox()
    published_before = len(api.published)
    h.commit_conflict[0] = True  # every attempt runs its work (incl. the outbox insert) then conflicts at commit
    h.statements.clear()
    try:
        status, body, _ = api.call("PATCH", f"serviceSpecification/{sid}", {"lifecycleStatus": "active"})
    finally:
        h.commit_conflict[0] = False
    assert status == 503 and body["reason"] == "ServiceUnavailable", body
    outbox_inserts = [s for _, s in h.statements if s.startswith("INSERT INTO service_catalog_outbox")]
    assert len(outbox_inserts) == 5  # bounded: whole unit re-run 5 times, then give up
    assert _spec_state(api, sid) == "test"  # nothing committed
    assert api.outbox() == before  # no outbox row
    assert len(api.published) == published_before  # no event published for an aborted attempt


# --------------------------------------------------------------------------------------
# CT-7  concurrent idempotent create replay
# --------------------------------------------------------------------------------------


def test_ct7__concurrent_idempotent_create__one_resource_original_body_or_in_progress(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A duplicate arriving while the first is mid-flight waits (bounded) and returns the
    ORIGINAL body - never a second resource; past the wait budget it is 503 CommandInProgress."""
    import time

    key = f"ct7-{uuid.uuid4()}"
    body = {"name": "CT7 Spec", "serviceRole": "CFS"}
    hdr = {"Idempotency-Key": key}
    results: dict[str, Any] = {}
    with Pause("first", "INSERT INTO service_catalog_spec ") as pause:
        t1 = _bg(results, "first", lambda: api.call("POST", "serviceSpecification", body, headers=hdr))
        assert pause.reached.wait(20)  # first request is mid-flight (idempotency record INPROGRESS)
        t2 = _bg(results, "dup", lambda: api.call("POST", "serviceSpecification", body, headers=hdr))
        time.sleep(1.5)  # the duplicate is now polling the in-progress record
        assert "dup" not in results
        pause.release()
        t1.join(30)
        t2.join(40)
    first, dup = results["first"], results["dup"]
    assert first[0] == 201 and dup[0] == 201, results
    assert dup[1]["id"] == first[1]["id"]  # the original result
    assert api.cluster.query("SELECT count(*) FROM service_catalog_spec WHERE name=%s", ("CT7 Spec",))[0][0] == 1
    assert api.outbox() == []  # create publishes nothing


def test_ct7__duplicate_past_the_wait_budget__503_command_in_progress(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "1")
    key = f"ct7c-{uuid.uuid4()}"
    body = {"name": "CT7c", "serviceRole": "CFS"}
    results: dict[str, Any] = {}
    with Pause("first", "INSERT INTO service_catalog_spec ") as pause:
        t1 = _bg(results, "first", lambda: api.call("POST", "serviceSpecification", body, headers={"Idempotency-Key": key}))
        assert pause.reached.wait(20)
        dup = api.call("POST", "serviceSpecification", body, headers={"Idempotency-Key": key})
        pause.release()
        t1.join(30)
    assert dup[0] == 503 and dup[1]["reason"] == "CommandInProgress", dup
    assert results["first"][0] == 201
    assert api.cluster.query("SELECT count(*) FROM service_catalog_spec WHERE name='CT7c'")[0][0] == 1


def test_ct7__racing_identical_creates__exactly_one_resource(api: Api) -> None:
    key = f"ct7b-{uuid.uuid4()}"
    body = {"name": "CT7b", "serviceRole": "RFS"}
    out = run_threads(
        a=lambda: api.call("POST", "serviceSpecification", body, headers={"Idempotency-Key": key}),
        b=lambda: api.call("POST", "serviceSpecification", body, headers={"Idempotency-Key": key}),
    )
    codes = sorted(v[0] for v in out.values())
    assert 201 in codes and set(codes) <= {201, 409, 503}, out
    assert api.cluster.query("SELECT count(*) FROM service_catalog_spec WHERE name='CT7b'")[0][0] == 1
