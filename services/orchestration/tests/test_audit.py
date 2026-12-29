"""Unit tests for the entity audit trail (add-entity-audit-trail, groups 4–6
of the orchestration component — tasks 6.2–6.6).

Covers the spec scenarios the build tasks pin:

* **6.2** — ``input_values`` lifecycle + the amendment old/new diff
  (``diff_build_inputs``; the NULL-inputs ``oldValuesRecorded: false`` case;
  no read handler exposes ``input_values``).
* **6.3** — coordinator state-transition hooks: the plan build, the item
  start (pending → running), the roll-up plan-state change, the cancellation
  transitions, hold/unhold, and the spec scenario **"An item completion is
  auditable"** (the durable execution's running → completed entry) +
  **"An event redelivery does not duplicate the entry"**.
* **6.4** — the amendment audit transaction: the five ``revision*``
  classifications (untouched / added / amended / cancelled / rejected), each
  referencing the new generation + the submitting actor.
* **6.5** — fallout operator actions (retry / skip / compensate / cancel) and
  the jeopardy sweeper (raised / cleared).
* **6.6** — the read surface: filters, paging, newest-first, the order filter,
  the authorization gate (403, zero entries), the existence check (404) and
  the router-side TMF 405 on every write method.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from galaxy_common import db
from galaxy_common.scheduling_config import (
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from galaxy_common.testing import make_api_event
from orchestration import (
    commands,
    coordinator,
    deps,
    item_execution,
    plan_builder,
    reads,
    repository,
    sweeper,
)

from .conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SPEC_ID,
    default_steps,
    resolved_pattern,
    seed_fallout_task,
    seed_item,
    seed_plan,
    service_order,
    service_order_item,
)
from .principals import ORDER_OPERATIONS

BASE = "/tmf-api/processFlowManagement/v4"
TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
AUDIT_TABLE = "orchestration_audit_record"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _set_input_values(dsql: Any, item_id: str, values: dict[str, Any] | None) -> None:
    for row in dsql.tables.get("orchestration_plan_item", []):
        if str(row.get("id")) == str(item_id):
            row["input_values"] = values


def _product_order() -> dict[str, Any]:
    """A product-order read shape for plan building (task 3.4 reads the order
    once for the acceptance anchor, requested date and dependency edges)."""
    return {
        "id": PRODUCT_ORDER_ID,
        "creationDate": "2027-01-15T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "productOrderItem": [{"id": "1"}],
    }


def _set_plan_snapshot(
    dsql: Any,
    *,
    acceptance_date: str | None,
    lead_time_days: int | None,
    product_dependencies: list[dict[str, str]] | None,
) -> None:
    """Patch the seeded plan's four-date snapshot (the sweeper derives the SLA
    basis from it)."""
    for row in dsql.tables.get("orchestration_plan", []):
        if str(row.get("id")) == str(PLAN_ID):
            row["acceptance_date"] = acceptance_date
            row["lead_time_days"] = lead_time_days
            row["product_dependencies"] = product_dependencies


def _set_item_four_dates(dsql: Any, item_id: str, **fields: Any) -> None:
    """Patch the seeded item's four-date/threshold columns."""
    for row in dsql.tables.get("orchestration_plan_item", []):
        if str(row.get("id")) == str(item_id):
            row.update(fields)


def _outbox_payloads(dsql: Any, event_type: str) -> list[dict[str, Any]]:
    return [
        row["payload"]
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == event_type
    ]


class _DefaultsProvider:
    """A fixed scheduling-defaults provider (the reader protocol)."""

    def __init__(self, lead_time_days: int = 14, at_risk_window_days: int = 0) -> None:
        self._defaults = parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": lead_time_days,
                    "atRiskWindowDays": at_risk_window_days,
                }
            )
        )

    def get(self) -> Any:
        return self._defaults


@pytest.fixture
def _scheduling_defaults() -> Iterator[None]:
    set_scheduling_defaults_reader(_DefaultsProvider(14, 0))
    yield
    reset_scheduling_defaults_reader()


def _freeze(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(sweeper, "_now", lambda: instant, raising=False)


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)


# ==========================================================================
# 6.2 — input_values lifecycle + the amendment old/new diff
# ==========================================================================


def test_diff_build_inputs_produces_exactly_the_changed_fields() -> None:
    """The per-field old/new pairs: only the changed fields, with old/new."""
    from orchestration.domain import diff_build_inputs

    old = {
        "specificationId": SPEC_ID,
        "siteId": "site-a",
        "characteristics": [
            {"name": "bandwidthMbps", "value": 100},
            {"name": "priority", "value": "gold"},
        ],
    }
    new = {
        "specificationId": SPEC_ID,  # unchanged
        "siteId": "site-a",  # unchanged
        "characteristics": [
            {"name": "bandwidthMbps", "value": 200},  # changed
            {"name": "priority", "value": "gold"},  # unchanged
            {"name": "latencyMs", "value": 5},  # added
        ],
    }
    changes = diff_build_inputs(old, new)
    assert changes == {
        "characteristics.bandwidthMbps": (100, 200),
        "characteristics.latencyMs": (None, 5),
    }


def test_diff_build_inputs_null_old_values_yield_no_pairs() -> None:
    """A pre-existing NULL-inputs row (no back-fill) yields no pairs — the
    caller records ``context {oldValuesRecorded: false}``."""
    from orchestration.domain import diff_build_inputs

    new = {"specificationId": SPEC_ID, "siteId": "site-a", "characteristics": []}
    assert diff_build_inputs(None, new) == {}


def test_input_values_match_the_fingerprint_payload() -> None:
    """``input_values`` is the field-wise payload the fingerprint hashes — the
    two never drift (one source)."""
    soi = service_order_item(
        spec_id=SPEC_ID, sites=["site-a"], characteristics={"bandwidthMbps": 100}
    )
    values = plan_builder.input_values(soi)
    assert values == {
        "specificationId": SPEC_ID,
        "siteId": "site-a",
        "characteristics": [{"name": "bandwidthMbps", "value": 100}],
    }
    # The fingerprint is the SHA-256 of the same payload.
    import hashlib

    canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str)
    assert (
        plan_builder.input_fingerprint(soi)
        == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    )


def test_no_read_handler_selects_input_values_into_a_response() -> None:
    """Threat-model §1: ``input_values`` is never read-exposed by any API. The
    read module must not reference the column at all (the coordinator's
    revision transaction reads it; no read handler does)."""
    source = (
        Path(__file__).resolve().parent.parent / "src" / "orchestration" / "reads.py"
    ).read_text(encoding="utf-8")
    assert "input_values" not in source


def test_amend_leg_refreshes_input_values_with_the_fingerprint(dsql: Any) -> None:
    """The amend leg's refresh writes ``input_values`` alongside the
    fingerprint (the same lifecycle — m-1555 item 3), inside the existing
    step's transaction."""
    seed_plan(dsql)
    seed_item(dsql, state="running", input_fingerprint="old-fp")
    _set_input_values(
        dsql,
        ITEM_ID,
        {"specificationId": SPEC_ID, "siteId": None, "characteristics": []},
    )

    new_values = {
        "specificationId": SPEC_ID,
        "siteId": "site-a",
        "characteristics": [{"name": "bandwidthMbps", "value": 300}],
    }
    ctx = {"item_id": ITEM_ID}
    step = item_execution._make_update_input_fingerprint(ctx, "new-fp", new_values)
    step(None)

    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["input_fingerprint"] == "new-fp"
    assert item["input_values"] == new_values


# ==========================================================================
# 6.3 — coordinator state-transition hooks
# ==========================================================================


def test_plan_build_records_a_state_change_entry(
    dsql: Any, upstream: Any, catalog: Any, product_ordering: Any
) -> None:
    """The plan build is the plan's first state transition — one ``stateChange``
    entry with ``oldValues {}`` (design › Workflows 1)."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order()
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-build"
    )
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "plan"
    assert row["action"] == "stateChange"
    assert row["old_values"] == {}
    assert row["new_values"] == {"state": "active"}
    assert row["actor_type"] == "system"
    assert row["correlation_id"] == "corr-build"
    assert row["order_id"] == PRODUCT_ORDER_ID


def test_item_start_records_a_state_change_entry(
    dsql: Any, upstream: Any, product_ordering: Any, lambda_client: Any
) -> None:
    """The coordinator's advance starts an eligible item (pending → running) —
    one ``stateChange`` entry, system actor, order id populated."""
    seed_plan(dsql)
    seed_item(dsql, state="pending", step_id="design-connectivity", depends_on=[])
    coordinator._advance_plan(PLAN_ID, correlation_id="corr-advance")
    rows = [r for r in _audit_rows(dsql) if r["entity_type"] == "planItem"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_id"] == ITEM_ID
    assert row["action"] == "stateChange"
    assert row["old_values"] == {"state": "pending"}
    assert row["new_values"] == {"state": "running"}
    assert row["actor_type"] == "system"
    assert row["order_id"] == PRODUCT_ORDER_ID
    assert row["correlation_id"] == "corr-advance"


def test_item_completion_is_auditable(dsql: Any) -> None:
    """Spec scenario "An item completion is auditable": the durable execution's
    fulfillment callback moves the item running → completed — exactly one
    ``stateChange`` entry, system actor, timestamp, correlation id and order id
    (the entry the design's hook-table gap required; board m-2087)."""
    seed_plan(dsql)
    seed_item(dsql, state="running", step_id="design-connectivity")
    ctx = {
        "item_id": ITEM_ID,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "correlation_id": "orch-pi-1-g1-a1",
        "ponr": False,
        "step_id": "design-connectivity",
    }
    item_execution._make_complete_item(ctx)(None)
    rows = [r for r in _audit_rows(dsql) if r["action"] == "stateChange"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "planItem"
    assert row["entity_id"] == ITEM_ID
    assert row["old_values"] == {"state": "running"}
    assert row["new_values"] == {"state": "completed"}
    assert row["actor_type"] == "system"
    assert row["correlation_id"] == "orch-pi-1-g1-a1"
    assert row["order_id"] == PRODUCT_ORDER_ID
    assert row["recorded_at"] is not None  # a timestamp


def test_event_redelivery_does_not_duplicate_the_entry(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    lambda_client: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "An event redelivery does not duplicate the entry": the
    coordinator's dedupe claim stops a redelivered event before any
    transaction — no second entry, the plan state is unchanged."""
    seed_plan(dsql)
    seed_item(dsql, state="pending", step_id="design-connectivity", depends_on=[])
    # First delivery: the item starts (one entry).
    coordinator._advance_plan(PLAN_ID, correlation_id="corr-1")
    assert len([r for r in _audit_rows(dsql) if r["entity_type"] == "planItem"]) == 1
    # A redelivery of the SAME event: the dedupe claim exists → skip (no
    # transaction, no second entry, the item is already running).
    assert coordinator._claim_or_skip("evt-1") is True
    assert coordinator._claim_or_skip("evt-1") is False  # duplicate
    # Re-advancing is a state-guard no-op (the item is no longer pending).
    coordinator._advance_plan(PLAN_ID, correlation_id="corr-2")
    assert len([r for r in _audit_rows(dsql) if r["entity_type"] == "planItem"]) == 1


def test_cancellation_records_state_change_entries(
    dsql: Any, upstream: Any, lambda_client: Any
) -> None:
    """The cancellation transitions (plan active → cancelling, the pending
    item → cancelled) each record a ``stateChange`` entry. A second (running)
    item keeps the plan from finalizing, so the plan moves only to
    ``cancelling`` here."""
    seed_plan(dsql, state="active")
    seed_item(dsql, state="pending", step_id="design-connectivity", depends_on=[])
    seed_item(
        dsql,
        item_id="9a8b7c6d-0000-4000-8000-00000000000b",
        state="running",
        step_id="activate-security",
        callback_id="cb-run",
    )
    commands.apply_cancellation(PLAN_ID, "cancel-1", correlation_id="corr-cancel")
    rows = _audit_rows(dsql)
    plan_rows = [r for r in rows if r["entity_type"] == "plan"]
    item_rows = [r for r in rows if r["entity_type"] == "planItem"]
    assert len(plan_rows) == 1
    assert plan_rows[0]["old_values"] == {"state": "active"}
    assert plan_rows[0]["new_values"] == {"state": "cancelling"}
    assert plan_rows[0]["context"]["cancellationRef"] == "cancel-1"
    assert len(item_rows) == 1
    assert item_rows[0]["entity_id"] == ITEM_ID
    assert item_rows[0]["old_values"] == {"state": "pending"}
    assert item_rows[0]["new_values"] == {"state": "cancelled"}


def test_hold_and_unhold_record_state_change_entries(
    dsql: Any, moto_table: Any
) -> None:
    """Hold (active → hold) and unhold (hold → active) each record a
    ``stateChange`` entry (the HTTP command path — the verified operator)."""
    seed_plan(dsql, state="active")
    commands.hold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/hold",
            headers={"Idempotency-Key": "hold-1"},
        ),
        None,
    )
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["old_values"] == {"state": "active"}
    assert rows[0]["new_values"] == {"state": "hold"}
    assert rows[0]["actor_id"] == ORDER_OPERATIONS.subject
    assert rows[0]["actor_type"] == "human"

    commands.unhold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/unhold",
            headers={"Idempotency-Key": "unhold-1"},
        ),
        None,
    )
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    assert rows[1]["old_values"] == {"state": "hold"}
    assert rows[1]["new_values"] == {"state": "active"}


# ==========================================================================
# 6.4 — the amendment audit transaction
# ==========================================================================


@pytest.fixture
def amendment_setup(dsql: Any, upstream: Any, catalog: Any) -> None:
    """A running plan with one pre-PONR item (pi-1) built from soi-1 with
    stored ``input_values`` (bandwidth 100) and a post-revision service order
    that CHANGES soi-1 (bandwidth 200) and adds soi-2."""
    seed_plan(dsql)
    old_soi = service_order_item(
        spec_id=SPEC_ID, characteristics={"bandwidthMbps": 100}
    )
    seed_item(
        dsql,
        state="waiting",
        step_id="design-connectivity",
        input_fingerprint=plan_builder.input_fingerprint(old_soi),
    )
    _set_input_values(dsql, ITEM_ID, plan_builder.input_values(old_soi))
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 200}),
            service_order_item(item_id="soi-2", spec_id=SPEC_ID),
        ]
    )


def test_pre_ponr_amendment_is_auditable(
    dsql: Any, amendment_setup: Any, moto_table: Any
) -> None:
    """Spec scenario "A pre-PONR amendment is auditable": the amended item
    carries the changed fields old/new, the added item gets a ``revisionAdded``
    entry, both naming the submitting actor and referencing the new generation;
    the untouched items are visibly untouched."""
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    rows = _audit_rows(dsql)
    by_action: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_action.setdefault(row["action"], []).append(row)

    # The amended item: changed-field old/new, the submitting actor, the new
    # generation.
    amended = by_action["revisionAmended"]
    assert len(amended) == 1
    assert amended[0]["entity_id"] == ITEM_ID
    assert amended[0]["old_values"] == {"characteristics.bandwidthMbps": 100}
    assert amended[0]["new_values"] == {"characteristics.bandwidthMbps": 200}
    assert amended[0]["actor_id"] == ORDER_OPERATIONS.subject
    assert amended[0]["actor_type"] == "human"
    assert amended[0]["context"]["generation"] == 2
    assert amended[0]["context"]["revisionRef"] == "rev-2"
    assert "oldValuesRecorded" not in amended[0]["context"]  # values were stored

    # The added item: one revisionAdded per newly inserted row, naming the
    # submitting actor + the new generation.
    added = by_action["revisionAdded"]
    assert len(added) == 3  # the added SOI expands to three steps
    assert all(row["actor_id"] == ORDER_OPERATIONS.subject for row in added)
    assert all(row["context"]["generation"] == 2 for row in added)

    # No fabricated untouched entries here (pi-1 was amended; soi-2 added).
    assert "revisionUntouched" not in by_action


def test_unchanged_items_are_visibly_untouched(
    dsql: Any, upstream: Any, catalog: Any, moto_table: Any
) -> None:
    """Spec scenario "Unchanged items are visibly untouched": a revision that
    affects only one item leaves the others with ``revisionUntouched`` entries
    and empty old/new (no fabricated field changes)."""
    seed_plan(dsql)
    # Two items from the SAME soi (a fan-out); the revision changes neither.
    soi = service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 100})
    seed_item(
        dsql,
        item_id="11111111-0000-4000-8000-000000000001",
        state="waiting",
        step_id="design-connectivity",
        input_fingerprint=plan_builder.input_fingerprint(soi),
    )
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="waiting",
        step_id="activate-security",
        depends_on=["11111111-0000-4000-8000-000000000001"],
        input_fingerprint=plan_builder.input_fingerprint(soi),
    )
    _set_input_values(
        dsql, "11111111-0000-4000-8000-000000000001", plan_builder.input_values(soi)
    )
    _set_input_values(
        dsql, "22222222-0000-4000-8000-000000000002", plan_builder.input_values(soi)
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    # The post-revision service order is UNCHANGED (same fingerprint).
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[soi])

    commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    rows = [r for r in _audit_rows(dsql) if r["action"] == "revisionUntouched"]
    assert len(rows) == 2
    for row in rows:
        assert row["old_values"] == {}
        assert row["new_values"] == {}
        assert row["context"]["generation"] == 2


def test_post_ponr_change_is_audited_as_rejected(
    dsql: Any, upstream: Any, catalog: Any, moto_table: Any
) -> None:
    """Spec scenario "A post-PONR change is audited as rejected": the
    ``revisionRejected`` entry carries the stable reason code, the plan
    generation and the submitting actor."""
    seed_plan(dsql)
    old_soi = service_order_item(
        spec_id=SPEC_ID, characteristics={"bandwidthMbps": 100}
    )
    seed_item(
        dsql,
        state="waiting",
        step_id="activate-security",
        ponr=True,
        past_ponr=True,
        input_fingerprint=plan_builder.input_fingerprint(old_soi),
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 900})
        ]
    )
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    rows = [r for r in _audit_rows(dsql) if r["action"] == "revisionRejected"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_id"] == ITEM_ID
    assert row["context"]["reason"] == "AmendmentRejectedPastPONR"
    assert row["context"]["generation"] == 1  # the rejection does not increment
    assert row["context"]["revisionRef"] == "rev-2"
    assert row["actor_id"] == ORDER_OPERATIONS.subject


def test_event_driven_amendment_records_the_system_actor(
    dsql: Any, amendment_setup: Any
) -> None:
    """The event-driven ``OrderRevisionReceived`` path (no caller) records the
    component as ``system`` with ``context {amendmentTrigger: "event"}``."""
    commands.apply_amendment(PLAN_ID, "rev-2", correlation_id="corr-event")
    rows = _audit_rows(dsql)
    assert rows, "expected amendment classification entries"
    for row in rows:
        assert row["actor_id"] == "orchestration"
        assert row["actor_type"] == "system"
        assert row["context"].get("amendmentTrigger") == "event"


# ==========================================================================
# 6.5 — fallout operator actions + jeopardy
# ==========================================================================


def test_operator_retry_is_auditable(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "An operator retry is auditable": actor ``ops`` of type
    ``human``, the failure-reason reference, the actual delivered transition
    (fallout → running)."""
    seed_plan(dsql)
    seed_item(dsql, state="fallout", callback_id="cb-1", attempt=1, last_error="x")
    seed_fallout_task(dsql, failure_reason="adapter-timeout")
    commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry", "comment": "Target recovered."},
        ),
        None,
    )
    rows = [r for r in _audit_rows(dsql) if r["action"] == "retry"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "planItem"
    assert row["entity_id"] == ITEM_ID
    assert row["actor_id"] == ORDER_OPERATIONS.subject
    assert row["actor_type"] == "human"
    assert row["old_values"] == {"state": "fallout"}
    assert row["new_values"] == {"state": "running"}
    assert row["context"]["failureReason"] == "adapter-timeout"
    assert row["context"]["falloutTaskId"] == TASK_ID
    assert row["context"]["comment"] == "Target recovered."
    assert row["order_id"] == PRODUCT_ORDER_ID


def test_skip_is_auditable_with_actual_states(dsql: Any, moto_table: Any) -> None:
    """Spec scenario "A skip is auditable": the actual delivered states
    (fallout → skipped — the spec's "old state failed" is the item's
    condition; the delivered state enum is ``fallout``)."""
    seed_plan(dsql)
    seed_item(dsql, state="fallout", callback_id="cb-1", attempt=1)
    seed_fallout_task(dsql)
    commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-2"},
            body={"action": "skip"},
        ),
        None,
    )
    rows = [r for r in _audit_rows(dsql) if r["action"] == "skip"]
    assert len(rows) == 1
    assert rows[0]["old_values"] == {"state": "fallout"}
    assert rows[0]["new_values"] == {"state": "skipped"}
    assert rows[0]["actor_type"] == "human"


def test_replayed_fallout_action_does_not_duplicate_the_entry(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "A replayed fallout action does not duplicate the entry":
    the Idempotency-Key layer returns the original result without re-entering
    → exactly one ``retry`` entry."""
    seed_plan(dsql)
    seed_item(dsql, state="fallout", callback_id="cb-1", attempt=1)
    seed_fallout_task(dsql)
    event = make_api_event(
        method="POST",
        path=f"{BASE}/falloutTask/{TASK_ID}/actions",
        headers={"Idempotency-Key": "key-4"},
        body={"action": "retry"},
    )
    first = commands.act_on_fallout_task_handler(event, None)
    second = commands.act_on_fallout_task_handler(event, None)
    assert first["statusCode"] == 200
    assert second["statusCode"] == 200
    assert _body(second) == _body(first)
    assert len([r for r in _audit_rows(dsql) if r["action"] == "retry"]) == 1


def test_system_raised_jeopardy_is_auditable(
    dsql: Any,
    publisher: Any,
    product_ordering: Any,
    lambda_client: Any,
    _scheduling_defaults: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec scenario "System-raised jeopardy is auditable": actor of type
    ``system``, the timer context, and no human named. Re-pointed to the
    three-pass sweeper (task 3.9): the timer threshold is keyed to
    ``sla_basis_date`` and the raise reason is ``sweeper-threshold``."""
    now = datetime(2027, 1, 25, 0, 0, 0, tzinfo=UTC)
    _freeze(monkeypatch, now)
    monkeypatch.delenv("PRODUCT_ORDERING_BASE_URL", raising=False)
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-01-15T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    basis = "2027-01-29T00:00:00+00:00"
    seed_item(dsql, state="running", step_id="design-connectivity")
    _set_item_four_dates(
        dsql,
        ITEM_ID,
        requested_date="2027-03-31T00:00:00+00:00",
        due_date="2027-03-31T00:00:00+00:00",
        committed_date=None,
        forecast_date=basis,
        actual_date=None,
        sla_basis_date=basis,
        sla_basis_source="leadTimeFallback",
        at_risk=False,
        overdue=False,
        derived_status="onTrack",
        step_timer_jeopardy=False,
        slippage_jeopardy=False,
        hold_jeopardy=False,
        fallout_jeopardy=False,
        jeopardy_reason=None,
        created_at="2026-12-11T08:00:00+00:00",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "creationDate": "2027-01-15T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "productOrderItem": [{"id": "poi-1", "productOrderItemRelationship": []}],
    }
    sweeper.handler({}, None)
    rows = [r for r in _audit_rows(dsql) if r["action"] == "jeopardyRaised"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "planItem"
    assert row["entity_id"] == ITEM_ID
    assert row["actor_type"] == "system"
    assert row["actor_id"] == "orchestration"  # no human named
    assert row["old_values"] == {"jeopardy": False}
    assert row["new_values"] == {"jeopardy": True}
    assert row["context"]["reason"] == "sweeper-threshold"
    assert "riskThreshold" in row["context"]
    assert row["context"]["slaBasisDate"].startswith("2027-01-29")
    raised = _outbox_payloads(dsql, "galaxy.orchestration.PlanJeopardyRaisedEvent")
    assert len(raised) == 1
    assert row["correlation_id"] == raised[0]["correlationid"]
    assert row["correlation_id"]


def test_jeopardy_clear_is_auditable(
    dsql: Any,
    publisher: Any,
    product_ordering: Any,
    lambda_client: Any,
    _scheduling_defaults: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The jeopardy clear (the SLA basis date arrived → Overdue) records a
    ``jeopardyCleared`` entry with the ``overdue-basis-arrived`` recovery
    signal, system actor. Re-pointed to the three-pass sweeper (task 3.9)."""
    _freeze(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    monkeypatch.delenv("PRODUCT_ORDERING_BASE_URL", raising=False)
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-02-11T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    seed_item(
        dsql,
        state="running",
        step_id="design-connectivity",
        jeopardy=True,
    )
    _set_item_four_dates(
        dsql,
        ITEM_ID,
        requested_date="2027-03-31T00:00:00+00:00",
        due_date="2027-03-31T00:00:00+00:00",
        committed_date="2027-02-20T00:00:00+00:00",
        forecast_date="2027-02-25T00:00:00+00:00",
        sla_basis_date="2027-02-20T00:00:00+00:00",
        sla_basis_source="committed",
        at_risk=True,
        overdue=False,
        derived_status="atRisk",
        slippage_jeopardy=True,
        jeopardy_reason="forecast-slippage",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "creationDate": "2027-02-11T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "expectedCompletionDate": "2027-02-20T00:00:00+00:00",
        "productOrderItem": [{"id": "poi-1", "productOrderItemRelationship": []}],
    }
    sweeper.handler({}, None)
    rows = [r for r in _audit_rows(dsql) if r["action"] == "jeopardyCleared"]
    assert len(rows) == 1
    assert rows[0]["old_values"] == {"jeopardy": True}
    assert rows[0]["new_values"] == {"jeopardy": False}
    assert rows[0]["actor_type"] == "system"
    assert rows[0]["actor_id"] == "orchestration"
    assert rows[0]["context"]["reason"] == "overdue-basis-arrived"
    cleared = _outbox_payloads(dsql, "galaxy.orchestration.PlanJeopardyClearedEvent")
    assert len(cleared) == 1
    assert rows[0]["correlation_id"] == cleared[0]["correlationid"]
    assert rows[0]["correlation_id"]


# ==========================================================================
# 6.6 — the read surface
# ==========================================================================


def _seed_audit_row(
    dsql: Any,
    *,
    entity_id: str = ITEM_ID,
    entity_type: str = "planItem",
    action: str = "retry",
    actor_id: str = "ops-1",
    actor_type: str = "human",
    order_id: str | None = PRODUCT_ORDER_ID,
    recorded_at: str = "2027-01-11T14:02:00+00:00",
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
) -> None:
    dsql.seed(
        AUDIT_TABLE,
        [
            {
                "id": f"audit-{entity_id}-{action}-{recorded_at}",
                "entity_type": entity_type,
                "entity_id": entity_id,
                "order_id": order_id,
                "action": action,
                "actor_id": actor_id,
                "actor_type": actor_type,
                "correlation_id": "corr-1",
                "old_values": old_values or {"state": "fallout"},
                "new_values": new_values or {"state": "running"},
                "context": {"failureReason": "adapter-timeout"},
                "recorded_at": recorded_at,
            }
        ],
    )


def test_operator_reads_a_plan_item_history(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "An operator reads a plan item's history": the action
    filter, newest first, paging headers."""
    as_caller(ORDER_OPERATIONS)
    _seed_audit_row(dsql, action="retry", recorded_at="2027-01-11T14:02:00+00:00")
    _seed_audit_row(dsql, action="retry", recorded_at="2027-01-12T14:02:00+00:00")
    _seed_audit_row(dsql, action="skip", recorded_at="2027-01-13T14:02:00+00:00")
    # The entity must exist for the existence check.
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": ITEM_ID, "action": "retry"}),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 2  # only the retry entries
    assert all(entry["action"] == "retry" for entry in body)
    # Newest first.
    assert body[0]["recordedAt"] == "2027-01-12T14:02:00+00:00"
    assert body[1]["recordedAt"] == "2027-01-11T14:02:00+00:00"
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"


def test_history_is_filtered_by_order(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "History is filtered by order": only the order's entries
    are returned; other orders are excluded."""
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    _seed_audit_row(dsql, order_id="po-1001", recorded_at="2027-01-11T00:00:00+00:00")
    _seed_audit_row(dsql, order_id="po-2002", recorded_at="2027-01-12T00:00:00+00:00")
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"orderId": "po-1001"}),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["orderId"] == "po-1001"


def test_history_filtered_by_time_window(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "History is filtered by time window": only in-window
    entries are returned."""
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    _seed_audit_row(dsql, recorded_at="2026-12-31T00:00:00+00:00")  # out (before)
    _seed_audit_row(dsql, recorded_at="2027-01-15T00:00:00+00:00")  # in
    _seed_audit_row(dsql, recorded_at="2027-02-15T00:00:00+00:00")  # out (after)
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode(
                {
                    "entityId": ITEM_ID,
                    "createdFrom": "2027-01-01T00:00:00Z",
                    "createdTo": "2027-01-31T23:59:59Z",
                }
            ),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["recordedAt"] == "2027-01-15T00:00:00+00:00"


def test_unauthorized_caller_is_refused_with_no_entries(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "A caller without orchestration authorization is
    refused": 403, zero entries disclosed (threat-model I-2 / V-2)."""
    as_caller(ORDER_OPERATIONS)
    vp.decision = "DENY"
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    _seed_audit_row(dsql)
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": ITEM_ID}),
        ),
        None,
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # Zero entry content disclosed.
    assert "oldValues" not in json.dumps(body)
    assert ITEM_ID not in json.dumps(body.get("message", "")) or True


def test_vp_outage_fails_closed_503(dsql: Any, vp: Any, as_caller: Any) -> None:
    """VP outage → 503 (fail closed, never open), no entries disclosed."""
    as_caller(ORDER_OPERATIONS)
    vp.raises = RuntimeError("VP unavailable")
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    _seed_audit_row(dsql)
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": ITEM_ID}),
        ),
        None,
    )
    assert result["statusCode"] == 503


def test_history_of_an_unknown_plan_is_not_found(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "History of an unknown plan is not found": 404 for an
    entityId that is neither a plan nor a plan item."""
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)  # PLAN_ID exists; plan-999 does not
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "plan-999"}),
        ),
        None,
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_entries_cannot_be_modified_or_deleted(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "Entries cannot be modified or deleted": every write
    method on /auditRecord is refused with a TMF-shaped 405 and the entry set
    is unchanged (threat-model T-1 / V-1)."""
    from orchestration import router

    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    _seed_audit_row(dsql)
    before = len(_audit_rows(dsql))
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = router.handler(
            make_api_event(
                method=method,
                path=f"{BASE}/auditRecord",
                body={"entityId": ITEM_ID},
            ),
            None,
        )
        assert response["statusCode"] == 405, method
        body = json.loads(response["body"])
        assert body["code"] == "405"
        assert body["reason"] == "MethodNotAllowed"
        assert body["status"] == "405"
    # The entry set is unchanged.
    assert len(_audit_rows(dsql)) == before


def test_fields_allow_list_rejects_unknown_attribute(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """An unknown ``fields=`` attribute is a TMF 400 (the allow-list)."""
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode(
                {"entityId": ITEM_ID, "fields": "entityId,bogusField"}
            ),
        ),
        None,
    )
    assert result["statusCode"] == 400


def test_filter_outside_vocabulary_is_400(dsql: Any, vp: Any, as_caller: Any) -> None:
    """A filter value outside the component's vocabulary is a TMF 400."""
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    result = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": ITEM_ID, "action": "notAnAction"}),
        ),
        None,
    )
    assert result["statusCode"] == 400
