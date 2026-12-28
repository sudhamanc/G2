"""Concurrency tests CT-1…CT-7 (tasks 7.3/7.4 of add-service-catalog).

Every test drives the **real** domain services and the **real** repository
work functions (the guard-write order of design › Guard rows G1–G3) against
:mod:`concurrentdb` — a DSQL fake with snapshot isolation, commit-time
``40001`` on write-write overlap of the same key, unique-constraint conflicts
at commit, named interleave points and guard-write suppression (the mutation
check).

| ID  | Interleaving                                             | Expected |
|-----|----------------------------------------------------------|----------|
| CT-1| two activations of rule v2 and v3 of one psv (v1 active) | exactly one active row + one ``active_rule_id``; each rule's events exactly once; **with the rule-head write removed the test must fail** (mutation check) |
| CT-2| rule activation targeting S ‖ retirement of S            | exactly one succeeds; never "active rule targets a retired spec"; the loser returns the domain error, not 500 |
| CT-3| attach of published pattern P ‖ retire of P              | exactly one succeeds; never "active reference to retired pattern" |
| CT-4| two pattern creations on one spec ‖ two spec creations   | distinct version numbers ``n, n+1`` (retry recomputes) |
| CT-5| publish ‖ content PATCH of the same pattern              | publish returns 200 only if the hash matched the committed state; otherwise ``409 DryRunRequired``; never published content that differs from the dry-run hash |
| CT-6| ``40001`` on every attempt                               | ``503 ServiceUnavailable``, no outbox row, no event |
| CT-7| idempotent create replayed concurrently (same key)       | one resource; the second caller gets the original body or ``503 CommandInProgress`` |

(req: service-catalog › Decomposition rules are versioned and deterministically
selected; Retiring a specification used by an active rule is refused;
fulfillment-patterns › Pattern lifecycle with dry run before publication;
Duplicate creation requests return the original result; threat-model T2/T3/D2.)
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from concurrentdb import ConcurrentDB, ConcurrentProvider
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from galaxy_fulfillment_dsl.canonical import canonical_document

from service_catalog.events import OutboxSink
from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.patterns import DryRunService, PatternService
from service_catalog.product_catalog_client import ProductSpecView
from service_catalog.repository import Repository
from service_catalog.rules import RuleService
from service_catalog.specs import SpecService

PSV = str(uuid.uuid4())
KNOWN = ConfigKnownSystems(frozenset({"cosmos", "oso", "nrm", "cpq"}))

#: A minimal valid DSL step (manualTask) for pattern creations.
_STEP: dict[str, Any] = {
    "id": "notify",
    "kind": "manualTask",
    "assigneeRole": "orderOperations",
    "taskType": "notifyCustomer",
    "dependsOn": [],
    "retryPolicy": {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1,
        "maxInterval": "PT1S",
    },
    "timeout": "P3D",
    "ponr": False,
}
#: A second, distinct valid step (for the CT-5 content edit).
_STEP_EDITED: dict[str, Any] = {
    **_STEP,
    "taskType": "notifyCustomerV2",
}


def _now() -> datetime:
    return datetime.now(UTC)


class _FakePublisher:
    """Collects published envelopes (the event leg)."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeCatalog:
    """The product-catalog port: one active product spec version."""

    def __init__(self, spec_id: str, links: tuple[tuple[str, str], ...]) -> None:
        self.view = ProductSpecView(
            id=spec_id,
            lifecycle_status="active",
            characteristics={},
            service_links=links,
        )

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        return self.view


class Harness:
    """The real services over the concurrent fake, with a recording sink."""

    def __init__(self, *, always_conflict: bool = False) -> None:
        self.db = ConcurrentDB()
        self.db.always_conflict = always_conflict
        self.provider = ConcurrentProvider(self.db)
        self.publisher = _FakePublisher()
        self.repo = Repository(self.provider, sleep=lambda _: None)
        self.sink = OutboxSink(publisher=lambda: self.publisher, provider=self.provider)
        self.repo.add_listener(self.sink)
        self.specs = SpecService(self.repo, sink=self.sink)
        self.patterns = PatternService(self.repo, KNOWN, sink=self.sink)
        self.dry_runs = DryRunService(self.repo, KNOWN)

    def rule_service(self, catalog: _FakeCatalog) -> RuleService:
        return RuleService(self.repo, catalog, sink=self.sink)

    # -- seeding ---------------------------------------------------------------
    def seed_spec(
        self,
        spec_id: str,
        *,
        status: str = "active",
        role: str = "CFS",
        family: str = "family",
        version: int = 1,
    ) -> None:
        self.db.seed(
            "service_catalog_spec",
            spec_id,
            {
                "id": spec_id,
                "family_key": family,
                "family_name": family,
                "version_number": version,
                "name": f"Spec {spec_id[:8]}",
                "description": None,
                "service_role": role,
                "lifecycle_status": status,
                "fulfillment_pattern_id": None,
                "row_version": 0,
                "created_at": _now(),
                "updated_at": _now(),
                "environment": "dev",
                "valid_from": None,
                "valid_to": None,
            },
        )

    def seed_rule(
        self,
        rule_id: str,
        psv: str,
        version: int,
        status: str,
        target_spec_ids: list[str],
    ) -> None:
        self.db.seed(
            "service_catalog_rule",
            rule_id,
            {
                "id": rule_id,
                "product_spec_id": psv,
                "version_number": version,
                "lifecycle_status": status,
                "condition_version": "1",
                "condition": "[]",
                "row_version": 0,
                "created_at": _now(),
                "updated_at": _now(),
                "environment": "dev",
            },
        )
        for position, spec_id in enumerate(target_spec_ids):
            target_id = str(uuid.uuid4())
            self.db.seed(
                "service_catalog_rule_target",
                target_id,
                {
                    "id": target_id,
                    "rule_id": rule_id,
                    "position": position,
                    "spec_id": spec_id,
                    "service_role": "CFS",
                    "multiplicity": "perItem",
                    "mappings": "[]",
                    "product_link_check": "linked",
                },
            )

    def seed_head(self, psv: str, active_rule_id: str | None) -> None:
        # The head is keyed (product_spec_id, environment); _row_key joins with ":".
        self.db.seed(
            "service_catalog_rule_head",
            f"{psv}:dev",
            {
                "product_spec_id": psv,
                "environment": "dev",
                "active_rule_id": active_rule_id,
                "row_version": 0,
                "updated_at": _now(),
            },
        )

    def seed_pattern(
        self,
        pattern_id: str,
        spec_id: str,
        *,
        version: int = 1,
        status: str = "published",
        steps: list[dict[str, Any]] | None = None,
        dry_run: bool = False,
    ) -> str:
        steps = steps if steps is not None else [_STEP]
        canonical, digest = canonical_document({"dslVersion": "1.0", "steps": steps})
        self.db.seed(
            "service_catalog_pattern",
            pattern_id,
            {
                "id": pattern_id,
                "spec_id": spec_id,
                "version_number": version,
                "name": "Pattern",
                "description": None,
                "lifecycle_status": status,
                "dsl_version": "1.0",
                "step_count": len(steps),
                "content": json.dumps(canonical),
                "content_sha256": digest,
                "row_version": 0,
                "created_at": _now(),
                "updated_at": _now(),
            },
        )
        if dry_run:
            self.db.seed(
                "service_catalog_dry_run",
                str(uuid.uuid4()),
                {
                    "id": str(uuid.uuid4()),
                    "pattern_id": pattern_id,
                    "content_sha256": digest,
                    "created_by": "seed",
                    "created_at": _now(),
                },
            )
        return digest

    # -- assertions ------------------------------------------------------------
    def active_rules(self, psv: str) -> list[str]:
        rows = [
            row
            for row in self.db.tables["service_catalog_rule"].values()
            if row["product_spec_id"] == psv and row["lifecycle_status"] == "active"
        ]
        return [row["id"] for row in rows]

    def head(self, psv: str) -> dict[str, Any] | None:
        return self.db.tables["service_catalog_rule_head"].get(f"{psv}:dev")

    def committed_events(self) -> list[dict[str, Any]]:
        """The committed outbox rows, parsed into their envelopes."""
        return [
            json.loads(row["payload"])
            for row in self.db.tables["service_catalog_outbox"].values()
        ]

    def event_pairs(self) -> list[tuple[str, str]]:
        """``(subject, lifecycleStatus)`` of every committed event."""
        pairs = []
        for envelope in self.committed_events():
            event = envelope["data"]["event"]
            body = next(iter(event.values()))
            pairs.append((envelope["subject"], body["lifecycleStatus"]))
        return sorted(pairs)


# ===========================================================================
# CT-1 — two activations of one product spec version (guard row G1)
# ===========================================================================


def _ct1_scenario(harness: Harness) -> tuple[str, str, str]:
    """Run the CT-1 interleaving; return ``(v1, v2, v3)`` rule ids."""
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id)
    v1, v2, v3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    harness.seed_rule(v1, PSV, 1, "active", [spec_id])
    harness.seed_rule(v2, PSV, 2, "draft", [spec_id])
    harness.seed_rule(v3, PSV, 3, "draft", [spec_id])
    harness.seed_head(PSV, v1)
    catalog = _FakeCatalog(PSV, ((spec_id, "CFS"),))
    rules = harness.rule_service(catalog)

    # The interleave: when A (activating v2) writes the rule head, B (activating
    # v3) runs to completion from the same snapshot.
    harness.db.interleave(
        "service_catalog_rule_head",
        lambda: rules.update(
            v3, {"lifecycleStatus": "active"}, authorization="Bearer t"
        ),
    )
    rules.update(v2, {"lifecycleStatus": "active"}, authorization="Bearer t")
    return v1, v2, v3


def test_ct1_two_activations_exactly_one_active_and_events_once() -> None:
    """CT-1: two concurrent activations of the same product spec version end
    with **exactly one** active rule row and one ``active_rule_id``; every
    rule's events are present exactly once (the aborted attempt's rows are
    discarded by the unit-of-work listener)."""
    harness = Harness()
    v1, v2, v3 = _ct1_scenario(harness)

    # Exactly one active rule, and the head points at it.
    active = harness.active_rules(PSV)
    assert len(active) == 1, f"expected exactly one active rule, got {active}"
    assert harness.head(PSV)["active_rule_id"] == active[0]
    # The loser was aborted and retried (the conflict was detected).
    assert harness.db.conflicts >= 1

    # Events: each (rule, state) pair exactly once — the aborted attempt's
    # outbox rows were discarded, never published.
    pairs = harness.event_pairs()
    assert len(pairs) == len(set(pairs)), f"duplicate events: {pairs}"
    # v1 retired (by the first committer), the first committer's rule retired
    # by the retry, the winner active: four distinct transitions in total.
    assert len(pairs) == 4, f"expected 4 committed events, got {pairs}"
    for subject, state in pairs:
        if subject == v1:
            assert state == "retired"
        elif subject == v2:
            assert state == "active"
        elif subject == v3:
            assert state in ("active", "retired")
    # The winner is active; the other two are retired.
    winner = active[0]
    assert winner in (v2, v3)
    loser = v3 if winner == v2 else v2
    retired = {subject for subject, state in pairs if state == "retired"}
    assert {v1, loser} <= retired


def test_ct1_mutation_check_removing_the_head_write_breaks_the_invariant() -> None:
    """CT-1 mutation check: with the rule-head write suppressed (the guard row
    removed), the same interleaving yields **two** active rules — the CT-1
    assertions above would fail, proving they detect the missing guard."""
    harness = Harness()
    harness.db.suppress("service_catalog_rule_head")
    _v1, v2, v3 = _ct1_scenario(harness)

    active = harness.active_rules(PSV)
    # Without the head write the two activations do not see each other's
    # predecessor: both end up active (the invariant is violated).
    assert len(active) == 2, (
        "mutation check failed to break the invariant — the CT-1 test would "
        f"not detect a missing guard write (active: {active})"
    )
    assert set(active) == {v2, v3}


# ===========================================================================
# CT-2 — rule activation ‖ spec retirement (guard row G2)
# ===========================================================================


def test_ct2_activation_and_retirement_exactly_one_succeeds() -> None:
    """CT-2: a rule activation targeting spec S and the retirement of S race;
    exactly one succeeds, an active rule never targets a retired spec, and the
    loser returns the domain error (``400 ReferenceNotActive``), not 500."""
    harness = Harness()
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id)
    rule_id = str(uuid.uuid4())
    harness.seed_rule(rule_id, PSV, 1, "draft", [spec_id])
    harness.seed_head(PSV, None)
    catalog = _FakeCatalog(PSV, ((spec_id, "CFS"),))
    rules = harness.rule_service(catalog)

    # The interleave: when A (the activation) writes the rule head, B retires
    # the spec to completion.
    harness.db.interleave(
        "service_catalog_rule_head",
        lambda: harness.specs.update(spec_id, {"lifecycleStatus": "retired"}),
    )
    with pytest.raises(TmfApiError) as exc_info:
        rules.update(rule_id, {"lifecycleStatus": "active"}, authorization="Bearer t")

    # The loser returns the domain error, not 500.
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "ReferenceNotActive"
    # Exactly one succeeded: the spec is retired, the rule is still draft.
    spec = harness.db.tables["service_catalog_spec"][spec_id]
    assert spec["lifecycle_status"] == "retired"
    rule = harness.db.tables["service_catalog_rule"][rule_id]
    assert rule["lifecycle_status"] == "draft"
    # Never "an active rule targets a retired spec".
    assert harness.active_rules(PSV) == []
    # Only the retirement published an event; the aborted activation did not.
    pairs = harness.event_pairs()
    assert pairs == [(spec_id, "retired")]


# ===========================================================================
# CT-3 — attach of a published pattern ‖ retire of the pattern (guard G3)
# ===========================================================================


def test_ct3_attach_and_retire_exactly_one_succeeds() -> None:
    """CT-3: attaching a published pattern and retiring it race; exactly one
    succeeds and an active spec never references a retired pattern."""
    harness = Harness()
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id)
    pattern_id = str(uuid.uuid4())
    harness.seed_pattern(pattern_id, spec_id, status="published")

    # The interleave: when A (the attach) bumps the pattern row, B retires the
    # pattern to completion.
    harness.db.interleave(
        "service_catalog_pattern SET row_version",
        lambda: harness.patterns.update(pattern_id, {"lifecycleStatus": "retired"}),
    )
    with pytest.raises(TmfApiError) as exc_info:
        harness.specs.attach_pattern(spec_id, pattern_id)

    # The loser returns the domain error (the pattern is no longer published).
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidPatternReference"
    # Exactly one succeeded: the pattern is retired…
    pattern = harness.db.tables["service_catalog_pattern"][pattern_id]
    assert pattern["lifecycle_status"] == "retired"
    # …and no active spec references it.
    spec = harness.db.tables["service_catalog_spec"][spec_id]
    assert spec["fulfillment_pattern_id"] is None
    # Only the retirement published an event.
    assert harness.event_pairs() == [(pattern_id, "retired")]


# ===========================================================================
# CT-4 — concurrent version creation (unique constraint, retry recomputes)
# ===========================================================================


def test_ct4_concurrent_pattern_creations_get_distinct_versions() -> None:
    """CT-4: two concurrent pattern creations on one spec get distinct version
    numbers ``n, n+1`` (the loser's commit conflicts on the unique key and the
    retry recomputes ``max+1``)."""
    harness = Harness()
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id)

    body = {
        "serviceSpecification": {"id": spec_id},
        "dslVersion": "1.0",
        "steps": [_STEP],
    }
    harness.db.interleave(
        "INSERT INTO service_catalog_pattern",
        lambda: harness.patterns.create(body),
    )
    first = harness.patterns.create(body)
    total, patterns = harness.patterns.list(offset=0, limit=10, spec_id=spec_id)
    versions = sorted(p["version"] for p in patterns)
    assert total == 2
    assert versions == [1, 2], f"expected distinct versions 1,2 got {versions}"
    assert first["version"] in (1, 2)
    assert harness.db.conflicts >= 1


def test_ct4_concurrent_spec_creations_get_distinct_versions() -> None:
    """CT-4: two concurrent spec creations in one family get distinct version
    numbers ``n, n+1``."""
    harness = Harness()
    body = {"name": "Concurrent Family", "serviceRole": "CFS"}
    harness.db.interleave(
        "INSERT INTO service_catalog_spec",
        lambda: harness.specs.create(body),
    )
    harness.specs.create(body)
    total, specs = harness.specs.list(
        offset=0, limit=10, family_name="Concurrent Family"
    )
    versions = sorted(s["version"] for s in specs)
    assert total == 2
    assert versions == [1, 2], f"expected distinct versions 1,2 got {versions}"
    assert harness.db.conflicts >= 1


# ===========================================================================
# CT-5 — publish ‖ content PATCH (the publication gate race)
# ===========================================================================


def test_ct5_publish_racing_a_content_edit_is_refused() -> None:
    """CT-5: publishing a pattern while its content is being edited never
    publishes content that differs from the dry-run hash — the publish
    conflicts, retries, re-reads the new hash and is refused ``409
    DryRunRequired``."""
    harness = Harness()
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id)
    pattern_id = str(uuid.uuid4())
    harness.seed_pattern(
        pattern_id, spec_id, status="test", steps=[_STEP], dry_run=True
    )

    # The interleave: when A (the publish) writes the pattern lifecycle, B
    # edits the content to completion (a new hash, no matching dry run).
    harness.db.interleave(
        "UPDATE service_catalog_pattern SET lifecycle_status",
        lambda: harness.patterns.update(pattern_id, {"steps": [_STEP_EDITED]}),
    )
    with pytest.raises(TmfApiError) as exc_info:
        harness.patterns.update(pattern_id, {"lifecycleStatus": "published"})

    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "DryRunRequired"
    pattern = harness.db.tables["service_catalog_pattern"][pattern_id]
    # The state is unchanged (still test) and the content is the edited one —
    # never published content that differs from the dry-run hash.
    assert pattern["lifecycle_status"] == "test"
    _, edited_digest = canonical_document(
        {"dslVersion": "1.0", "steps": [_STEP_EDITED]}
    )
    assert pattern["content_sha256"] == edited_digest
    # No publication event was published.
    assert harness.event_pairs() == []


# ===========================================================================
# CT-6 — OCC exhaustion (40001 on every attempt)
# ===========================================================================


def test_ct6_conflict_on_every_attempt_is_503_with_no_outbox_row() -> None:
    """CT-6: a transaction that conflicts on every attempt ends as ``503
    ServiceUnavailable`` with **no** outbox row and **no** published event."""
    harness = Harness(always_conflict=True)
    spec_id = str(uuid.uuid4())
    harness.seed_spec(spec_id, status="test")

    with pytest.raises(TmfApiError) as exc_info:
        harness.specs.update(spec_id, {"lifecycleStatus": "active"})

    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    # The retry budget was exhausted (5 attempts, each conflicting).
    assert harness.db.conflicts == 5
    # Nothing committed: no outbox row, no event, state unchanged.
    assert harness.db.tables["service_catalog_outbox"] == {}
    assert harness.publisher.published == []
    spec = harness.db.tables["service_catalog_spec"][spec_id]
    assert spec["lifecycle_status"] == "test"


# ===========================================================================
# CT-7 — concurrent idempotent create replay
# ===========================================================================

_IDEMPOTENCY_TABLE = "galaxy-idempotency-ct7"


@pytest.fixture
def moto_idempotency(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", _IDEMPOTENCY_TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "5")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName=_IDEMPOTENCY_TABLE)
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName=_IDEMPOTENCY_TABLE,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    yield


def _gateway(core: Any):
    from aws_lambda_powertools.utilities.idempotency import DynamoDBPersistenceLayer
    from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec

    return IdempotencyGateway(
        "ct7-handler",
        IdempotencySpec(required=True),
        core,
        persistence=DynamoDBPersistenceLayer(table_name=_IDEMPOTENCY_TABLE),
        sleep=lambda _s: time.sleep(0.01),
    )


def _event_and_request(key: str):
    from types import SimpleNamespace

    event = {
        "version": "2.0",
        "headers": {"idempotency-key": key},
        "requestContext": {"http": {"method": "POST", "path": "/test"}},
        "isBase64Encoded": False,
        "body": json.dumps({"name": "resource"}),
    }
    request = SimpleNamespace(
        headers={"idempotency-key": key}, json={"name": "resource"}
    )
    return event, request


class _FakeLambdaContext:
    function_name = "ct7-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def test_ct7_concurrent_replay_returns_the_original_body(
    moto_idempotency: None,
) -> None:
    """CT-7: a create replayed concurrently with the same key creates **one**
    resource; the second caller waits for the first and receives the original
    body."""
    from galaxy_common.idempotency import IdempotencySpec  # noqa: F401

    started = threading.Event()
    release = threading.Event()
    created: list[str] = []

    def core(request: Any) -> dict[str, Any]:
        resource_id = str(uuid.uuid4())
        created.append(resource_id)  # the "resource" is created exactly once
        started.set()
        release.wait(timeout=5)  # hold the IN_PROGRESS window open
        return {
            "statusCode": 201,
            "body": json.dumps({"id": resource_id}),
            "headers": {"content-type": "application/json"},
        }

    gateway = _gateway(core)
    event, request = _event_and_request("key-ct7")

    holder = threading.Thread(
        target=lambda: gateway.execute(event, _FakeLambdaContext(), request)
    )
    holder.start()
    assert started.wait(timeout=5), "the first execution did not start"

    # The concurrent replay waits for the first to complete, then replays its
    # stored response.
    result: dict[str, Any] = {}

    def replay() -> None:
        result["response"] = gateway.execute(event, _FakeLambdaContext(), request)

    waiter = threading.Thread(target=replay)
    waiter.start()
    time.sleep(0.1)  # let the waiter reach the wait loop
    release.set()
    holder.join(timeout=5)
    waiter.join(timeout=10)

    assert len(created) == 1, f"the resource was created {len(created)} times"
    first = result["response"]
    assert first["statusCode"] == 201
    assert json.loads(first["body"])["id"] == created[0]


def test_ct7_concurrent_replay_over_budget_is_503_command_in_progress(
    moto_idempotency: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CT-7: when the concurrent duplicate never completes within the wait
    budget, the second caller gets ``503 CommandInProgress``."""
    monkeypatch.setenv("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "0.2")
    started = threading.Event()
    release = threading.Event()

    def core(request: Any) -> dict[str, Any]:
        started.set()
        release.wait(timeout=5)
        return {"statusCode": 201, "body": "{}", "headers": {}}

    gateway = _gateway(core)
    event, request = _event_and_request("key-ct7-stuck")

    holder = threading.Thread(
        target=lambda: gateway.execute(event, _FakeLambdaContext(), request)
    )
    holder.start()
    assert started.wait(timeout=5)

    with pytest.raises(TmfApiError) as exc_info:
        gateway.execute(event, _FakeLambdaContext(), request)

    release.set()
    holder.join(timeout=5)

    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "CommandInProgress"
