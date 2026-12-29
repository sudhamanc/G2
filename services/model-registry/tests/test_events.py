"""Unit tests for the event publication (task 5.1).

Covers the EventSpec construction per type, the same-transaction outbox
write, the ``assert_no_secrets`` rejection of a credential-shaped envelope
(fail closed — T-6), the no-``orderid`` invariant and the publish-failure
absorption (the sweeper republishes).
"""

from __future__ import annotations

import importlib
import json
import logging
from typing import Any, cast

import pytest
from conftest import FakePublisher
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import db
from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublishError, OutboxRow
from galaxy_common.outbox import OutboxBinding
from galaxy_common.secrets import SecretLeakError

from model_registry import deps, events, repository

PROFILE_ROW = {
    "id": "9c1f4a2e-0000-4000-8000-000000000001",
    "name": "reasoning",
    "provider": "openai",
    "base_url": "https://api.openai.com/v1",
    "model_id": "gpt-4o",
    "auth_type": "apiKey",
    "secret_reference": (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-a1b2c3"
    ),
    "timeout_seconds": 60,
    "max_tokens": 4096,
    "fallback_profile_name": None,
    "state": "inactive",
}

BINDING_ROW = {
    "id": "4d8e2b1a-0000-4000-8000-000000000001",
    "agent": "order-intake",
    "profile_name": "fast",
}


# --------------------------------------------------------------------------
# Outbox table configuration (review-code-2/SEC-02)
# --------------------------------------------------------------------------


def test_outbox_table_reads_env_with_constant_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review-code-2/SEC-02: ``GALAXY_OUTBOX_TABLE`` (set by the stack) is
    now read — not dead config. The constant is the default."""
    monkeypatch.setenv("GALAXY_OUTBOX_TABLE", "model_registry_outbox")
    assert events.outbox_table() == "model_registry_outbox"
    monkeypatch.delenv("GALAXY_OUTBOX_TABLE", raising=False)
    assert events.outbox_table() == "model_registry_outbox"
    # The module-level constant the writer uses matches the default.
    assert events.OUTBOX_TABLE == "model_registry_outbox"


def test_env_outbox_table_resolved_at_import_and_bound_to_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convergence delta §G.4 (task 2.11): ``OUTBOX_TABLE = outbox_table()``
    stays the import-time ``GALAXY_OUTBOX_TABLE`` resolution, and the shared
    ``OUTBOX`` binding receives that resolved constant — not a hardcoded
    default and not a per-call env read."""
    custom = "model_registry_outbox_envpin"
    assert custom != events.outbox_table()  # a real override, not the default
    try:
        with monkeypatch.context() as m:
            m.setenv("GALAXY_OUTBOX_TABLE", custom)
            importlib.reload(events)
            assert events.outbox_table() == custom
            assert events.OUTBOX_TABLE == custom
            assert isinstance(events.OUTBOX, OutboxBinding)
            assert events.OUTBOX.table == events.OUTBOX_TABLE == custom
            # The binding holds the constant resolved at import, not the live
            # env: a later env change does not move the binding's table.
            m.setenv("GALAXY_OUTBOX_TABLE", "model_registry_outbox_other")
            assert events.OUTBOX.table == custom
    finally:
        # Restore the default-env module state for the rest of the suite.
        monkeypatch.delenv("GALAXY_OUTBOX_TABLE", raising=False)
        importlib.reload(events)


def test_invalid_env_outbox_table_fails_closed_at_binding_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convergence delta §G.4 (task 2.11) / review focus: an invalid
    ``GALAXY_OUTBOX_TABLE`` fails closed at binding construction (``ValueError``
    that never echoes the rejected value) — the env-resolved value can never
    reach SQL text unvalidated."""
    hostile = "model_registry_outbox\n"
    try:
        with monkeypatch.context() as m:
            m.setenv("GALAXY_OUTBOX_TABLE", hostile)
            with pytest.raises(ValueError) as excinfo:
                importlib.reload(events)
            message = str(excinfo.value)
            assert "invalid SQL identifier" in message
            assert "model_registry_outbox" not in message
    finally:
        monkeypatch.delenv("GALAXY_OUTBOX_TABLE", raising=False)
        importlib.reload(events)


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def test_profile_state_change_spec_construction() -> None:
    spec = events.profile_state_change_spec(
        row=PROFILE_ROW, change_type="deactivated", actor="user-admin"
    )
    assert spec.component == "model-registry"
    assert spec.event_type == "ModelProfileStateChangeEvent"
    assert spec.subject == PROFILE_ROW["id"]
    assert spec.order_id is None  # non-order event — no orderid extension
    body = spec.event["modelProfile"]
    assert body["id"] == PROFILE_ROW["id"]
    assert body["name"] == "reasoning"
    assert body["state"] == "inactive"
    assert body["changeType"] == "deactivated"
    assert body["actor"] == "user-admin"
    assert body["@type"] == "ModelProfile"
    # The body carries identity/state/actor — never a credential value.
    rendered = json.dumps(spec.event)
    assert "sk-" not in rendered
    assert "secretReference" not in rendered


def test_binding_change_spec_construction() -> None:
    spec = events.binding_change_spec(
        row=BINDING_ROW,
        previous_profile_name="reasoning",
        profile_name="fast",
        change_type="rebound",
        actor="user-admin",
    )
    assert spec.component == "model-registry"
    assert spec.event_type == "AgentModelBindingChangeEvent"
    assert spec.subject == BINDING_ROW["id"]
    assert spec.order_id is None
    body = spec.event["agentModelBinding"]
    assert body["agent"] == "order-intake"
    assert body["previousProfileName"] == "reasoning"
    assert body["profileName"] == "fast"
    assert body["changeType"] == "rebound"
    assert body["actor"] == "user-admin"


# --------------------------------------------------------------------------
# Same-transaction outbox writes (design §7, D9)
# --------------------------------------------------------------------------


def test_outbox_row_written_in_the_mutation_transaction() -> None:
    conn = FakeDSQL()
    provider = FakeDSQLProvider(conn)

    def work(conn: Any) -> Any:
        row = repository.insert_profile(
            conn,
            name="reasoning",
            provider="openai",
            base_url="https://api.openai.com/v1",
            model_id="gpt-4o",
            auth_type="apiKey",
            secret_reference=PROFILE_ROW["secret_reference"],
            timeout_seconds=60,
            max_tokens=4096,
            fallback_profile_name=None,
        )
        return events.write_profile_event(
            conn,
            row=row,
            change_type="created",
            actor="user-admin",
            correlation_id="corr-1",
        )

    outbox_row = db.transaction(work, provider=provider)
    # Both rows committed in the one transaction.
    assert len(conn.tables["model_registry_profile"]) == 1
    assert len(conn.tables["model_registry_outbox"]) == 1
    stored = conn.tables["model_registry_outbox"][0]
    assert stored["id"] == outbox_row.id
    assert stored["event_type"] == "ModelProfileStateChangeEvent"
    # The subject is the affected resource id (the inserted profile's id).
    assert stored["aggregate_id"] == str(conn.tables["model_registry_profile"][0]["id"])
    # Envelope invariants: one id (eventId == envelope id == row id),
    # correlationid = the mutation's correlation id, NO orderid.
    envelope = outbox_row.envelope
    assert envelope["id"] == stored["id"]
    assert envelope["data"]["eventId"] == stored["id"]
    assert envelope["source"] == "urn:galaxy:model-registry"
    assert envelope["type"] == "galaxy.model-registry.ModelProfileStateChangeEvent"
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope


def test_aborted_transaction_never_double_publishes() -> None:
    """T-12: the audit + outbox rows roll back with the mutation — an
    aborted attempt publishes nothing."""
    conn = FakeDSQL()
    provider = FakeDSQLProvider(conn)

    def work(conn: Any) -> Any:
        row = repository.insert_profile(
            conn,
            name="reasoning",
            provider="openai",
            base_url="https://api.openai.com/v1",
            model_id="gpt-4o",
            auth_type="apiKey",
            secret_reference=PROFILE_ROW["secret_reference"],
            timeout_seconds=60,
            max_tokens=4096,
            fallback_profile_name=None,
        )
        events.write_profile_event(
            conn,
            row=row,
            change_type="created",
            actor="user-admin",
            correlation_id="corr-2",
        )
        raise RuntimeError("mutation failed after the event write")

    with pytest.raises(RuntimeError):
        db.transaction(work, provider=provider)
    # Everything rolled back — no profile, no outbox row.
    assert not conn.tables.get("model_registry_profile")
    assert not conn.tables.get("model_registry_outbox")


def test_credential_shaped_envelope_is_rejected_fail_closed() -> None:
    """T-6: ``assert_no_secrets`` guards the FULL envelope before the row is
    written — a credential-shaped value is rejected (SecretLeakError) and no
    row is stored."""
    conn = FakeDSQL()
    poisoned = {**PROFILE_ROW, "name": "token=hunter2abcdef"}
    with pytest.raises(SecretLeakError):
        events.write_profile_event(
            conn,
            row=poisoned,
            change_type="created",
            actor="user-admin",
            correlation_id="corr-3",
        )
    assert not conn.tables.get("model_registry_outbox")


# --------------------------------------------------------------------------
# Publish ordering (failure absorbed — the sweeper recovers)
# --------------------------------------------------------------------------


def test_publish_success_marks_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeDSQL()
    conn.seed(
        "model_registry_outbox",
        [{"id": "row-1", "published_at": None}],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    publisher = FakePublisher()
    deps.set_publisher(publisher)
    outbox_row = events.OutboxRow(
        id="row-1",
        envelope={"id": "row-1", "data": {"eventId": "row-1"}},
    )
    events.publish_rows([outbox_row], provider=FakeDSQLProvider(conn))
    assert len(publisher.published) == 1
    assert conn.tables["model_registry_outbox"][0]["published_at"] is not None


def test_publish_failure_is_absorbed_and_the_row_stays_unpublished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On HubPublishError the mutation is unaffected (already committed); the
    row stays unpublished and the sweeper republishes it."""
    conn = FakeDSQL()
    conn.seed(
        "model_registry_outbox",
        [{"id": "row-2", "published_at": None}],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    publisher = FakePublisher(raises=HubPublishError(500, "hub down"))
    deps.set_publisher(publisher)
    outbox_row = events.OutboxRow(
        id="row-2",
        envelope={"id": "row-2", "data": {"eventId": "row-2"}},
    )
    # Never raises — the failure is absorbed.
    events.publish_rows([outbox_row], provider=FakeDSQLProvider(conn))
    assert conn.tables["model_registry_outbox"][0]["published_at"] is None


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


def test_hub_publish_failure_logs_status_and_emits_publish_failures_metric(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Convergence acceptance (design §G / task 2.13; py-common › The ten
    shared-tail emitters use the same publish-tail contract): the
    model-registry emitter produces the same observable recovery contract as
    the other nine — a ``HubPublishError(503)`` is absorbed, the warning
    carries ``eventId`` and ``status`` 503, ``PublishFailures`` increments by
    one, and the row stays unpublished for the recovery sweep."""
    caplog.set_level(logging.WARNING)
    recorder = _RecordingMetrics()
    monkeypatch.setattr("galaxy_common.outbox._metrics", recorder)
    conn = FakeDSQL()
    conn.seed(
        "model_registry_outbox",
        [{"id": "row-4", "published_at": None}],
    )
    provider = cast(ConnectionProvider, FakeDSQLProvider(conn))
    deps.set_provider(provider)
    deps.set_publisher(FakePublisher(raises=HubPublishError(503, "hub unavailable")))
    outbox_row = OutboxRow(
        id="row-4",
        envelope={"id": "row-4", "data": {"eventId": "row-4"}},
    )
    events.publish_rows([outbox_row], provider=provider)  # never raises
    assert recorder.records == [("PublishFailures", "Count", 1)]
    failed = [
        record
        for record in caplog.records
        if getattr(record, "eventId", None) == "row-4"
    ]
    assert len(failed) == 1
    assert getattr(failed[0], "status", None) == 503
    assert conn.tables["model_registry_outbox"][0]["published_at"] is None


def test_publish_generic_error_is_absorbed(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeDSQL()
    conn.seed(
        "model_registry_outbox",
        [{"id": "row-3", "published_at": None}],
    )
    deps.set_provider(FakeDSQLProvider(conn))

    class ExplodingPublisher:
        def publish(self, envelope: dict[str, Any]) -> None:
            raise ValueError("unexpected")

    deps.set_publisher(ExplodingPublisher())
    outbox_row = events.OutboxRow(
        id="row-3",
        envelope={"id": "row-3", "data": {"eventId": "row-3"}},
    )
    events.publish_rows([outbox_row], provider=FakeDSQLProvider(conn))
    assert conn.tables["model_registry_outbox"][0]["published_at"] is None
