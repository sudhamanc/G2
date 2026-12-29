"""Events (task 5.1): EventSpecs, same-transaction outbox rows, post-commit publish."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg.errors
import pytest
from galaxy_common.events import HubPublishError
from galaxy_common.observability import use_correlation
from galaxy_common.tmf import TmfApiError
from memstore import MemStore, install
from service_catalog_fakedb import Provider, ScriptedDB
from test_rules import FakeCatalog

from service_catalog import events
from service_catalog.events import OutboxSink
from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.patterns import DryRunService, PatternService
from service_catalog.rules import RuleService
from service_catalog.specs import SpecService

AUTH = "Bearer SENTINEL-TOKEN-events"
PSV = str(uuid.uuid4())
SAMPLE = {
    "sampleOrderItem": {
        "productSpecificationVersionId": str(uuid.uuid4()),
        "sites": [{"id": "A"}],
    }
}


class FakePublisher:
    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db = ScriptedDB()
        self.store = MemStore()
        self.repository = install(monkeypatch, self.store, self.db)
        self.publisher: FakePublisher | None = FakePublisher()
        self.sink = OutboxSink(
            publisher=lambda: self.publisher, provider=Provider(self.db)
        )
        self.repository.add_listener(self.sink)
        known = ConfigKnownSystems.from_env({})
        self.specs = SpecService(self.repository, sink=self.sink)
        self.patterns = PatternService(self.repository, known, sink=self.sink)
        self.dry = DryRunService(self.repository, known)
        self.catalog = FakeCatalog()
        self.catalog.put(spec_id=PSV)
        self.rules = RuleService(self.repository, self.catalog, sink=self.sink)

    # -- inspection -----------------------------------------------------------------
    def outbox_inserts(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [
            (s, p)
            for s, p in self.db.executed
            if s.startswith("INSERT INTO service_catalog_outbox")
        ]

    def marked(self) -> list[str]:
        return [
            str(p[0])
            for s, p in self.db.executed
            if s.startswith("UPDATE service_catalog_outbox")
        ]

    def envelopes(self) -> list[dict[str, Any]]:
        assert self.publisher is not None
        return self.publisher.published

    # -- helpers ---------------------------------------------------------------------
    def spec(self, *states: str) -> str:
        sid = str(self.specs.create({"name": "svc", "serviceRole": "CFS"})["id"])
        for state in states:
            self.specs.update(sid, {"lifecycleStatus": state})
        return sid

    def pattern(self, spec_id: str) -> str:
        step = {"id": "a", "kind": "callSystem", "system": "oso", "operation": "x", "completionMode": "callback",
                "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1, "maxInterval": "PT1S"},
                "timeout": "P1D"}  # fmt: skip
        return str(
            self.patterns.create(
                {"serviceSpecification": {"id": spec_id}, "steps": [step]}
            )["id"]
        )

    def rule(self, spec_id: str) -> str:
        body = {
            "productSpecificationVersionId": PSV,
            "targets": [
                {
                    "serviceSpecificationId": spec_id,
                    "serviceRole": "CFS",
                    "multiplicity": "perItem",
                }
            ],
        }
        return str(self.rules.create(body, authorization=AUTH)["id"])


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    yield Harness(monkeypatch)


# -- envelope shape ---------------------------------------------------------------------------


def test_service_specification_activation_publishes_one_event(h: Harness) -> None:
    sid = h.spec("test")
    with use_correlation("corr-1"):
        h.specs.update(sid, {"lifecycleStatus": "active"})
    env = h.envelopes()[-1]
    assert env["type"] == "galaxy.service-catalog.ServiceSpecificationStateChangeEvent"
    assert env["source"] == "urn:galaxy:service-catalog" and env["subject"] == sid
    assert env["specversion"] == "1.0" and env["datacontenttype"] == "application/json"
    assert (
        env["correlationid"] == "corr-1" and "orderid" not in env
    )  # required / omitted
    assert (
        env["data"]["eventId"] == env["id"] and env["data"]["correlationId"] == "corr-1"
    )
    assert env["data"]["eventType"] == "ServiceSpecificationStateChangeEvent"
    assert env["data"]["event"] == {
        "serviceSpecification": {"id": sid, "name": "svc", "version": 1, "familyName": "svc", "serviceRole": "CFS", "lifecycleStatus": "active"}
    }  # fmt: skip
    insert = h.outbox_inserts()[-1][1]  # (id, aggregate_id, event_type, payload)
    assert (
        insert[0] == env["id"]
        and insert[1] == sid
        and insert[2] == "ServiceSpecificationStateChangeEvent"
    )
    assert json.loads(insert[3]) == env  # the stored payload IS the published envelope
    assert h.marked()[-1] == env["id"]


def test_every_transition_publishes_exactly_one_event(h: Harness) -> None:
    sid = h.spec()
    assert (len(h.outbox_inserts()), len(h.envelopes())) == (0, 0)  # creation: nothing
    for n, state in enumerate(("test", "active", "retired"), start=1):
        h.specs.update(sid, {"lifecycleStatus": state})
        assert len(h.outbox_inserts()) == n == len(h.envelopes())
    assert [
        e["data"]["event"]["serviceSpecification"]["lifecycleStatus"]
        for e in h.envelopes()
    ] == ["test", "active", "retired"]


def test_a_correlation_id_is_always_present_even_without_a_request_context(
    h: Harness,
) -> None:
    sid = h.spec()
    h.specs.update(sid, {"lifecycleStatus": "test"})
    assert h.envelopes()[-1]["correlationid"]


# -- fulfillment patterns ------------------------------------------------------------------------


def test_publication_publishes_one_pattern_event_and_rejections_publish_nothing(
    h: Harness,
) -> None:
    pid = h.pattern(h.spec())
    h.patterns.update(pid, {"lifecycleStatus": "test"})
    before = len(h.outbox_inserts())
    with pytest.raises(TmfApiError) as ei:
        h.patterns.update(pid, {"lifecycleStatus": "published"})
    assert ei.value.reason == "DryRunRequired"
    assert len(h.outbox_inserts()) == before  # rejected publication: no row, no event
    h.dry.run(pid, SAMPLE, "u")  # a dry run publishes nothing
    assert len(h.outbox_inserts()) == before
    with use_correlation("corr-2"):
        h.patterns.update(pid, {"lifecycleStatus": "published"})
    env = h.envelopes()[-1]
    assert (
        env["type"] == "galaxy.service-catalog.FulfillmentPatternStateChangeEvent"
        and env["subject"] == pid
    )
    assert env["correlationid"] == "corr-2" and "orderid" not in env
    assert env["data"]["event"]["fulfillmentPattern"] == {
        "id": pid, "serviceSpecificationId": h.store.patterns[pid]["spec_id"], "versionNumber": 1, "lifecycleStatus": "published"
    }  # fmt: skip


def test_attach_detach_and_pattern_creation_publish_nothing(h: Harness) -> None:
    sid = h.spec("test", "active")
    n = len(h.outbox_inserts())
    pid = h.pattern(sid)
    h.patterns.update(pid, {"lifecycleStatus": "test"})
    h.dry.run(pid, SAMPLE, "u")
    h.patterns.update(pid, {"lifecycleStatus": "published"})
    n += 2  # test + published
    h.specs.attach_pattern(sid, pid)
    h.specs.detach_pattern(sid)
    assert len(h.outbox_inserts()) == n


# -- rules -----------------------------------------------------------------------------------------


def test_rule_activation_publishes_an_event_and_creation_does_not(h: Harness) -> None:
    sid = h.spec("test", "active")
    n = len(h.outbox_inserts())
    rid = h.rule(sid)
    assert len(h.outbox_inserts()) == n
    with use_correlation("corr-3"):
        h.rules.update(rid, {"lifecycleStatus": "active"}, authorization=AUTH)
    env = h.envelopes()[-1]
    assert (
        env["type"] == "galaxy.service-catalog.DecompositionRuleStateChangeEvent"
        and env["subject"] == rid
    )
    assert "orderid" not in env and env["correlationid"] == "corr-3"
    assert env["data"]["event"]["decompositionRule"] == {
        "id": rid, "productSpecificationVersionId": PSV, "versionNumber": 1, "lifecycleStatus": "active"
    }  # fmt: skip
    assert len(h.outbox_inserts()) == n + 1


def test_activation_that_retires_a_predecessor_publishes_both_events_predecessor_first(
    h: Harness,
) -> None:
    sid = h.spec("test", "active")
    v1, v2 = h.rule(sid), h.rule(sid)
    h.rules.update(v1, {"lifecycleStatus": "active"}, authorization=AUTH)
    start = len(h.envelopes())
    with use_correlation("corr-4"):
        h.rules.update(v2, {"lifecycleStatus": "active"}, authorization=AUTH)
    new = h.envelopes()[start:]
    assert [
        (e["subject"], e["data"]["event"]["decompositionRule"]["lifecycleStatus"])
        for e in new
    ] == [(v1, "retired"), (v2, "active")]
    assert {e["correlationid"] for e in new} == {"corr-4"} and len(
        {e["id"] for e in new}
    ) == 2


def test_a_rejected_rule_activation_publishes_nothing(h: Harness) -> None:
    sid = h.spec("test", "active")
    rid = h.rule(sid)
    h.catalog.put(state="draft", spec_id=PSV)
    n = len(h.outbox_inserts())
    with pytest.raises(TmfApiError):
        h.rules.update(rid, {"lifecycleStatus": "active"}, authorization=AUTH)
    assert len(h.outbox_inserts()) == n and len(h.envelopes()) == n


def test_rejected_spec_transition_publishes_nothing(h: Harness) -> None:
    sid = h.spec()
    n = len(h.outbox_inserts())
    with pytest.raises(TmfApiError):
        h.specs.update(sid, {"lifecycleStatus": "active"})
    assert len(h.outbox_inserts()) == n == len(h.envelopes())


# -- transactional behavior ---------------------------------------------------------------------------


def test_the_outbox_row_is_written_inside_the_state_change_transaction(
    h: Harness,
) -> None:
    sid = h.spec()
    h.db.committed.clear()
    h.specs.update(sid, {"lifecycleStatus": "test"})
    assert any(
        s.startswith("INSERT INTO service_catalog_outbox") for s, _ in h.db.committed
    )


def test_rollback_leaves_no_row_and_publishes_nothing(h: Harness) -> None:
    spec = {
        "id": str(uuid.uuid4()),
        "name": "n",
        "version_number": 1,
        "family_name": "n",
        "service_role": "CFS",
        "lifecycle_status": "test",
    }

    def work(conn: Any) -> None:
        h.sink.spec_transition(conn, spec, "draft")
        raise RuntimeError("failure after the write")

    with pytest.raises(RuntimeError):
        h.repository.run(work)
    assert h.db.committed == [] and any(
        "service_catalog_outbox" in s for s, _ in h.db.rolled_back
    )
    assert h.envelopes() == [] and h.marked() == []
    h.repository.run(
        lambda conn: None
    )  # the next unit of work must not publish the aborted row
    assert h.envelopes() == []


def test_occ_retry_publishes_only_the_committed_attempts_row(h: Harness) -> None:
    spec = {
        "id": str(uuid.uuid4()),
        "name": "n",
        "version_number": 1,
        "family_name": "n",
        "service_role": "CFS",
        "lifecycle_status": "test",
    }
    attempts = [0]

    def work(conn: Any) -> None:
        h.sink.spec_transition(conn, spec, "draft")
        attempts[0] += 1
        if attempts[0] == 1:
            raise psycopg.errors.SerializationFailure("OC000")

    h.repository.run(work)
    inserts = h.outbox_inserts()
    assert attempts[0] == 2 and len(inserts) == 2
    assert [e["id"] for e in h.envelopes()] == [
        inserts[1][1][0]
    ]  # the retry's row only
    assert h.marked() == [inserts[1][1][0]]


# -- publish failures --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        HubPublishError(503, "hub down"),
        RuntimeError("token exchange failed"),
        TimeoutError(),
    ],
)
def test_publish_failure_leaves_the_row_unpublished_and_the_response_unaffected(
    h: Harness, failure: Exception
) -> None:
    sid = h.spec()
    h.publisher = FakePublisher(raises=failure)
    out = h.specs.update(
        sid, {"lifecycleStatus": "test"}
    )  # still returns normally (2xx)
    assert out["lifecycleStatus"] == "test"
    assert (
        len(h.outbox_inserts()) == 1 and h.marked() == []
    )  # row stays; the sweeper recovers it
    assert h.store.specs[sid]["lifecycle_status"] == "test"


def test_marking_failure_is_absorbed(h: Harness) -> None:
    sid = h.spec()
    h.db.on("UPDATE service_catalog_outbox", RuntimeError("db hiccup"))
    assert h.specs.update(sid, {"lifecycleStatus": "test"})["lifecycleStatus"] == "test"
    assert len(h.envelopes()) == 1


def test_no_configured_publisher_is_not_an_error(h: Harness) -> None:
    sid = h.spec()
    h.publisher = None
    assert h.specs.update(sid, {"lifecycleStatus": "test"})["lifecycleStatus"] == "test"
    assert len(h.outbox_inserts()) == 1 and h.marked() == []


class _RecordingMetrics:
    """The metric seam (mirrors the §C.1 case 2 recorder): Powertools Metrics
    is a no-op outside Lambda, so the shared tail's metric is asserted by
    monkeypatching ``galaxy_common.outbox._metrics``."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


def test_none_publisher_skips_with_canonical_warning_without_failure_metric(
    h: Harness,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convergence acceptance (design §G.2 / §A.2, task 2.13; py-common ›
    Missing publisher skips without a failure metric): service-catalog's
    constructor-injected ``None`` publisher is now the canonical shared-tail
    skip — one warning carrying ``eventId`` and the request's
    ``correlation_id``, no publish attempted, NO ``PublishFailures`` metric,
    and the row left unpublished for the recovery sweep."""
    caplog.set_level(logging.WARNING)
    recorder = _RecordingMetrics()
    monkeypatch.setattr("galaxy_common.outbox._metrics", recorder)
    sid = h.spec()
    h.publisher = None
    with use_correlation("corr-skip"):
        out = h.specs.update(sid, {"lifecycleStatus": "test"})
    assert out["lifecycleStatus"] == "test"  # the response is unaffected
    inserts = h.outbox_inserts()
    assert len(inserts) == 1
    row_id = str(inserts[0][1][0])
    assert h.marked() == []  # the sweeper recovers the unpublished row
    skipped = [
        record
        for record in caplog.records
        if getattr(record, "eventId", None) == row_id
    ]
    assert len(skipped) == 1
    assert "no hub publisher configured" in skipped[0].getMessage()
    assert getattr(skipped[0], "correlation_id", None) == "corr-skip"
    assert recorder.records == []


def test_secret_shaped_event_data_is_refused_before_any_row_is_written(
    h: Harness,
) -> None:
    from galaxy_common.secrets import SecretLeakError

    spec = {"id": str(uuid.uuid4()), "name": "AKIA" + "ABCDEFGHIJKLMNOP", "version_number": 1,
            "family_name": "n", "service_role": "CFS", "lifecycle_status": "test"}  # fmt: skip
    with pytest.raises(SecretLeakError):
        h.repository.run(lambda conn: h.sink.spec_transition(conn, spec, "draft"))
    assert h.outbox_inserts() == [] and h.envelopes() == []


def test_event_spec_builders_are_pure_and_order_free() -> None:
    spec = events.spec_event(
        {
            "id": "i",
            "name": "n",
            "version_number": 2,
            "family_name": "f",
            "service_role": "RFS",
            "lifecycle_status": "active",
        }
    )
    assert (
        spec.order_id is None
        and spec.component == "service-catalog"
        and spec.subject == "i"
    )
    assert events.OUTBOX_TABLE == "service_catalog_outbox"


def test_deps_wire_the_real_outbox_sink_and_publisher_end_to_end(api: Any) -> None:
    """Through the router with the default sink: one committed row, one publish, then marked."""
    from service_catalog import deps

    deps.set_sink(
        None
    )  # use the production wiring (OutboxSink on the request's repository)
    publisher = FakePublisher()
    deps.set_publisher(publisher)
    status, spec, _ = api.call(
        "POST",
        "serviceSpecification",
        {"name": "n", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "w1"},
    )
    assert status == 201 and publisher.published == []  # creation publishes nothing
    status, _, _ = api.call(
        "PATCH",
        f"serviceSpecification/{spec['id']}",
        {"lifecycleStatus": "test"},
        headers={"X-Correlation-Id": "corr-e2e"},
    )
    assert status == 200
    (envelope,) = publisher.published
    assert (
        envelope["subject"] == spec["id"]
        and envelope["correlationid"] == "corr-e2e"
        and "orderid" not in envelope
    )
    publisher.raises = None
    deps.set_publisher(FakePublisher(raises=HubPublishError(503, "down")))
    status, _, _ = api.call(
        "PATCH", f"serviceSpecification/{spec['id']}", {"lifecycleStatus": "active"}
    )
    assert status == 200  # publish failure never changes the response
