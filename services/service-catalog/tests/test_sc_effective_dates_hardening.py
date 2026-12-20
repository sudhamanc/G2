"""Test-hardening suite (task group 10) for add-catalog-effective-dates-and-promotion —
service-catalog effective dates.

The service-catalog spec delta's effective-dates scenarios (set at creation,
contradictory window, immutable once active, activation gate) had only
migration/schema coverage in the build; this file pins the observable
behaviour independently:

- S1 "Effective dates are set at creation and readable"
- S2 "A contradictory effective window is rejected"
- S3 "Effective dates cannot change once the version is active"
- S4 "Activation before validFrom is refused" (409 NotYetEffective, state
  unchanged, no event)
- S5 "Activation after validFrom succeeds" (200 active, one event)

S1–S3 run over the in-memory ``MemStore`` (the suite's service fixture);
S4/S5 run over ``sc_fakedb`` (the generic in-memory SQL engine that evaluates
the activation gate's ``valid_from > now()`` against real stored rows).

Run: ``uv run pytest services/service-catalog/tests/test_sc_effective_dates_hardening.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError
from memstore import MemStore, RecordingSink, install
from sc_fakedb import FakeDSQL, FakeDSQLProvider

from service_catalog import repository as repo
from service_catalog.specs import SpecService

FUTURE = (datetime.now(UTC) + timedelta(days=365)).isoformat()
PAST = (datetime.now(UTC) - timedelta(days=1)).isoformat()


def _err(call: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as ei:
        call()
    return ei.value


# ---------------------------------------------------------------------------
# S1–S3 — MemStore-backed SpecService (the suite's service fixture)
# ---------------------------------------------------------------------------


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


def _create(svc: SpecService, **kw: Any) -> dict[str, Any]:
    body = {"name": "Effective Dates Spec", "serviceRole": "CFS", **kw}
    return svc.create(body)


def test_sc_effective_dates_set_at_creation_and_readable(svc: SpecService) -> None:
    """S1: create in draft with validFrom (future) and no validTo → 201; the
    read returns validFrom equal to the submitted date and no validTo."""
    spec = _create(svc, validFrom=FUTURE)
    assert spec["lifecycleStatus"] == "draft"
    assert spec["validFrom"] == FUTURE
    assert "validTo" not in spec, "an absent bound is unbounded (omitted)"
    read = svc.get(spec["id"])
    assert read["validFrom"] == FUTURE
    assert "validTo" not in read


def test_sc_contradictory_effective_window_rejected(
    svc: SpecService, store: MemStore
) -> None:
    """S2: validTo at/before validFrom → 400 InvalidInput, nothing stored."""
    e = _err(
        lambda: _create(
            svc, validFrom="2027-03-01T00:00:00Z", validTo="2027-02-01T00:00:00Z"
        )
    )
    assert e.reason == "InvalidInput"
    assert store.specs == {}, "nothing is stored"


def test_sc_contradictory_effective_window_on_patch_rejected(
    svc_sc: tuple[SpecService, RecordingSink],
) -> None:
    """S2b (patch leg): a merge-patch setting validTo at/before the stored
    validFrom → 400 InvalidInput, the stored window unchanged. Runs over
    sc_fakedb (the real specs.py over the faithful SQL fake that persists
    effective dates), which the contract harness's MemStore does not."""
    svc, sink = svc_sc
    spec = _create(svc, validFrom="2027-03-01T00:00:00Z")
    before = svc.get(spec["id"])
    e = _err(lambda: svc.update(spec["id"], {"validTo": "2027-02-01T00:00:00Z"}))
    assert e.reason == "InvalidInput"
    assert "validTo" in (e.message or ""), "the 400 names the window violation"
    after = svc.get(spec["id"])
    assert after["validFrom"] == before["validFrom"], "the stored window is unchanged"
    assert "validTo" not in after, "the rejected patch stores nothing"
    assert sink.events == [], "a rejected patch publishes no event"


def test_sc_effective_dates_immutable_once_active(svc: SpecService) -> None:
    """S3: a merge-patch changing validTo on an active version → 409, the stored
    effective dates are unchanged."""
    spec = _create(svc, validFrom=PAST)
    svc.update(spec["id"], {"lifecycleStatus": "test"})
    svc.update(spec["id"], {"lifecycleStatus": "active"})
    before = svc.get(spec["id"])["validFrom"]
    e = _err(lambda: svc.update(spec["id"], {"validTo": FUTURE}))
    assert e.reason == "StateConflict"
    after = svc.get(spec["id"])
    assert after["validFrom"] == before and "validTo" not in after


# ---------------------------------------------------------------------------
# S4/S5 — activation gate over sc_fakedb (evaluates valid_from > now())
# ---------------------------------------------------------------------------


@pytest.fixture
def svc_sc() -> Iterator[tuple[SpecService, RecordingSink]]:
    """A SpecService over the generic in-memory SQL engine (sc_fakedb), which
    evaluates the activation gate against real stored rows, plus its sink."""
    conn = FakeDSQL()
    sink = RecordingSink()
    yield SpecService(repo.Repository(FakeDSQLProvider(conn)), sink=sink), sink


def _promote_to_test(svc: SpecService, spec_id: str) -> None:
    svc.update(spec_id, {"lifecycleStatus": "test"})


def test_sc_activation_before_valid_from_refused(
    svc_sc: tuple[SpecService, RecordingSink],
) -> None:
    """S4: test → active while now() < validFrom → 409 NotYetEffective naming
    the date; the state remains test and no event is published."""
    svc, sink = svc_sc
    spec = _create(svc, validFrom=FUTURE)
    _promote_to_test(svc, spec["id"])
    before = len(sink.events)
    e = _err(lambda: svc.update(spec["id"], {"lifecycleStatus": "active"}))
    assert e.reason == "NotYetEffective"
    assert FUTURE[:10] in (e.message or ""), "the error names the validFrom date"
    assert svc.get(spec["id"])["lifecycleStatus"] == "test", "state unchanged"
    assert len(sink.events) == before, "the refused activation publishes no event"


def test_sc_activation_after_valid_from_succeeds(
    svc_sc: tuple[SpecService, RecordingSink],
) -> None:
    """S5: test → active once validFrom has passed → 200 active and exactly one
    state-change event reporting active."""
    svc, sink = svc_sc
    spec = _create(svc, validFrom=PAST)
    _promote_to_test(svc, spec["id"])
    active = svc.update(spec["id"], {"lifecycleStatus": "active"})
    assert active["lifecycleStatus"] == "active"
    # The activation publishes exactly one state-change event reporting active
    # (the earlier draft→test transition is a separate event).
    active_events = [ev for ev in sink.events if ev[3] == "active"]
    assert active_events == [("spec", spec["id"], "test", "active")], (
        "exactly one state-change event reporting active"
    )
