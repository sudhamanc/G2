"""Parameterized SQL work functions for ``galaxy_common.db.transaction()``
(task 2.3).

Whole-transaction OCC retry on ``40001``/``OC000`` (jittered backoff, ≤ 5
attempts) lives in :func:`galaxy_common.db.transaction` — every function here
is a plain work function the caller runs inside one transaction. The plan row
is the OCC hot spot: plan-row roll-up updates are **separate small
transactions** from item-row updates (design › Data model), and plan
aggregates are derived from the item rows, never accumulated on the plan row.

Every statement is composed through the validated helpers
(``galaxy_common.db.select_from`` / ``count_from`` — identifiers validated
fail-closed, clause fragments fixed literals joined inside the helpers) with
``%s`` placeholders — values are always parameters, never interpolated into
the statement text (AGENTS.md §8.4, ADR-0033; TM-ORCH-09). The ``fields=``
selection is a **post-query projection**
applied in the read handlers — it never reaches the SQL text; the collection
filters and the ``{id}`` path values are bound parameters. The ready-item
load selects the plan's items (``WHERE plan_id = %s``) and the dependency
edges are resolved in Python (:mod:`orchestration.domain`), never in SQL.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from galaxy_common.db import Executor, count_from, select_from

__all__ = [
    "cancel_open_manual_task_for_item",
    "cancel_pending_item",
    "compare_and_set_revision_ref",
    "complete_item_from_manual",
    "complete_manual_task_row",
    "count_manual_tasks",
    "increment_plan_generation",
    "insert_fallout_task",
    "insert_item",
    "insert_manual_task",
    "insert_plan",
    "insert_revision",
    "list_audit_records",
    "list_fallout_tasks",
    "list_inflight_items",
    "list_items",
    "list_jeopardy_items",
    "list_manual_tasks",
    "list_plans",
    "list_unconfirmed_running_items",
    "load_fallout_task",
    "load_item",
    "load_items_for_plan",
    "load_manual_task",
    "load_order_status",
    "load_plan",
    "load_plan_by_product_order",
    "load_plan_by_service_order",
    "load_revisions_for_plan",
    "resolve_fallout_task",
    "retry_item",
    "set_item_jeopardy",
    "set_item_past_ponr",
    "set_plan_cancellation_ref",
    "set_plan_hold",
    "skip_item",
    "start_item",
    "transition_item_to_waiting_manual",
    "update_item_callback",
    "update_item_derived_status",
    "update_item_execution",
    "update_item_external_refs",
    "update_item_four_dates",
    "update_item_input_fingerprint",
    "update_item_input_values",
    "update_item_jeopardy_sources",
    "update_item_rollover",
    "update_item_state",
    "update_open_manual_task_characteristics",
    "update_plan_snapshot",
    "update_plan_state",
    "upsert_order_status",
]


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_PLAN_COLUMNS: tuple[str, ...] = (
    "id",
    "service_order_id",
    "product_order_id",
    "state",
    "generation",
    "jeopardy",
    "hold_reason",
    "cancellation_ref",
    "last_applied_revision_ref",
    "created_at",
    "updated_at",
    # add-four-date-model (design › D1): the forecast snapshot, indices 11-13.
    "acceptance_date",
    "lead_time_days",
    "product_dependencies",
)
_INSERT_PLAN = (
    "INSERT INTO orchestration_plan "
    "(id, service_order_id, product_order_id, acceptance_date, "
    "lead_time_days, product_dependencies) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)
_SELECT_PLAN_BY_ID = select_from(
    _PLAN_COLUMNS, "orchestration_plan", where=("id = %s",)
)
_SELECT_PLAN_BY_SERVICE_ORDER = select_from(
    _PLAN_COLUMNS, "orchestration_plan", where=("service_order_id = %s",)
)
_SELECT_PLAN_BY_PRODUCT_ORDER = select_from(
    _PLAN_COLUMNS, "orchestration_plan", where=("product_order_id = %s",)
)
#: Plan-row roll-up update (the OCC hot spot — the caller runs it in its own
#: small transaction, separate from the item-row updates).
_UPDATE_PLAN_STATE = (
    "UPDATE orchestration_plan SET state = %s, jeopardy = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_PLAN_HOLD = (
    "UPDATE orchestration_plan SET state = %s, hold_reason = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_PLAN_CANCELLATION_REF = (
    "UPDATE orchestration_plan SET cancellation_ref = %s, updated_at = now() "
    "WHERE id = %s"
)
#: The revision-dedupe compare-and-set: the UPDATE only lands when the stored
#: ref differs from the incoming one (``IS DISTINCT FROM`` treats NULL as a
#: comparable value) — a redelivered revision notification is a no-op
#: (rowcount 0), never a second diff.
_UPDATE_PLAN_REVISION_REF = (
    "UPDATE orchestration_plan "
    "SET last_applied_revision_ref = %s, updated_at = now() "
    "WHERE id = %s AND last_applied_revision_ref IS DISTINCT FROM %s"
)
#: The plan snapshot (add-four-date-model, design › orchestration DDL): the
#: acceptance anchor, the resolved lead-time snapshot taken at plan build and
#: the opaque jsonb product dependency edge snapshot. Nullable columns; the
#: caller diffs against the stored row and calls this only on a change.
_UPDATE_PLAN_SNAPSHOT = (
    "UPDATE orchestration_plan SET acceptance_date = %s, lead_time_days = %s, "
    "product_dependencies = %s, updated_at = now() WHERE id = %s"
)

_ITEM_COLUMNS: tuple[str, ...] = (
    "id",
    "plan_id",
    "service_order_id",
    "product_order_id",
    "service_order_item_id",
    "pattern_id",
    "pattern_version",
    "step_id",
    "step_name",
    "site_id",
    "input_fingerprint",
    "depends_on",
    "state",
    "ponr",
    "past_ponr",
    "attempt",
    "execution_generation",
    "started_execution_generation",
    "started_attempt",
    "execution_arn",
    "execution_name",
    "callback_id",
    "external_refs",
    "jeopardy",
    "jeopardy_raised_at",
    "due_date",
    "resume_state",
    "last_error",
    "state_changed_at",
    "created_at",
    "updated_at",
    "input_values",
    # add-capability-registry (design §3.3): the ten new columns at indices
    # 32-41 — pinned capability routing (written only by insert_item on the
    # plan-build / amendment-add paths), the manual-task pointer and the
    # completion data (jsonb; confined to this table).
    "capability_name",
    "adapter_kind",
    "adapter_id",
    "routing_rule_id",
    "resolved_system_id",
    "resolved_operation",
    "resolved_completion_mode",
    "resolved_at",
    "manual_task_id",
    "completion_data",
    # add-four-date-model (task 3.3): indices 42-56 — the four dates, the SLA
    # basis, the derived status and the jeopardy sources.
    "product_order_item_id",
    "requested_date",
    "committed_date",
    "forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "at_risk",
    "overdue",
    "derived_status",
    "step_timer_jeopardy",
    "slippage_jeopardy",
    "hold_jeopardy",
    "fallout_jeopardy",
    "jeopardy_reason",
)
_INSERT_ITEM = (
    "INSERT INTO orchestration_plan_item "
    "(id, plan_id, service_order_id, product_order_id, service_order_item_id, "
    "pattern_id, pattern_version, step_id, step_name, site_id, "
    "input_fingerprint, input_values, depends_on, "
    "ponr, due_date, "
    "capability_name, adapter_kind, adapter_id, routing_rule_id, "
    "resolved_system_id, resolved_operation, resolved_completion_mode, "
    "resolved_at, manual_task_id, completion_data, "
    "product_order_item_id, requested_date, committed_date, forecast_date, "
    "actual_date, sla_basis_date, sla_basis_source, at_risk, overdue, "
    "derived_status, step_timer_jeopardy, slippage_jeopardy, hold_jeopardy, "
    "fallout_jeopardy, jeopardy_reason) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ITEM_BY_ID = select_from(
    _ITEM_COLUMNS, "orchestration_plan_item", where=("id = %s",)
)
#: The ready-item load: the plan's items, edges resolved in Python.
_SELECT_ITEMS_FOR_PLAN = select_from(
    _ITEM_COLUMNS,
    "orchestration_plan_item",
    where=("plan_id = %s",),
    order_by=("created_at",),
)
#: The conditional start (design › Data model / OCC): the UPDATE only lands
#: while the item is still ``pending`` — rowcount 0 means someone else started
#: it, and the caller treats that as a no-op (a lost race degrades to a
#: recovered duplicate, never a doubled item).
_START_ITEM = (
    "UPDATE orchestration_plan_item "
    "SET state = 'running', started_execution_generation = %s, "
    "started_attempt = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The terminal-state update with the monotonic ``past_ponr`` true-only guard
#: (``past_ponr = past_ponr OR %s`` — passing ``False`` can never clear an
#: already-crossed fact).
_UPDATE_ITEM_STATE = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, past_ponr = past_ponr OR %s, last_error = %s, "
    "state_changed_at = now(), updated_at = now() "
    "WHERE id = %s"
)

#: The PONR-fact persistence (the coordinator's ancestor propagation — D5/Q5):
#: sets ``past_ponr`` **true-only** (monotonic; the ``OR`` guard can never
#: clear an already-crossed fact) without touching the item's state.
_SET_ITEM_PAST_PONR = (
    "UPDATE orchestration_plan_item "
    "SET past_ponr = past_ponr OR %s, state_changed_at = now(), "
    "updated_at = now() "
    "WHERE id = %s"
)

#: The execution-tracking writes (the plan-item durable execution): the
#: execution stamps its own ARN + name (``load-context``), the active control-
#: callback id (``invoke-system`` / a wait re-entry), the external refs
#: (``invoke-system`` — ``assert_no_secrets`` ran before the write, TM-ORCH-06)
#: and the rollover persistence (``resume_state`` + the generation bump).
_UPDATE_ITEM_EXECUTION = (
    "UPDATE orchestration_plan_item "
    "SET execution_arn = %s, execution_name = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_ITEM_CALLBACK = (
    "UPDATE orchestration_plan_item SET callback_id = %s, updated_at = now() "
    "WHERE id = %s"
)
#: The amend leg's fingerprint refresh (D8): after an in-place amendment the
#: item's build inputs are the post-revision characteristics, so the
#: build-time ``input_fingerprint`` is updated to the amended fingerprint —
#: otherwise the next revision's diff would compare against the stale
#: build-time fingerprint and re-flag an already-amended item as changed.
_UPDATE_ITEM_INPUT_FINGERPRINT = (
    "UPDATE orchestration_plan_item SET input_fingerprint = %s, "
    "updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_ITEM_EXTERNAL_REFS = (
    "UPDATE orchestration_plan_item SET external_refs = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_ITEM_ROLLOVER = (
    "UPDATE orchestration_plan_item "
    "SET resume_state = %s, execution_generation = %s, "
    "started_execution_generation = %s, updated_at = now() "
    "WHERE id = %s"
)
_SET_ITEM_JEOPARDY = (
    "UPDATE orchestration_plan_item "
    "SET jeopardy = %s, jeopardy_raised_at = %s, updated_at = now() "
    "WHERE id = %s"
)
#: add-four-date-model (task 3.3): the diff-friendly full-column-set update
#: helpers, keyed by the item id (``WHERE id = %s``). The caller diffs the
#: computed values against the stored row and calls a helper only when a
#: value changed. ``due_date`` is the requested-date alias — written in
#: lockstep with ``requested_date``.
_UPDATE_ITEM_FOUR_DATES = (
    "UPDATE orchestration_plan_item SET requested_date = %s, due_date = %s, "
    "committed_date = %s, forecast_date = %s, actual_date = %s, "
    "sla_basis_date = %s, sla_basis_source = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_ITEM_DERIVED_STATUS = (
    "UPDATE orchestration_plan_item SET at_risk = %s, overdue = %s, "
    "derived_status = %s, updated_at = now() WHERE id = %s"
)
#: The effective ``jeopardy`` flag + ``jeopardy_raised_at`` stay owned by
#: :func:`set_item_jeopardy`; this helper writes the four persisted source
#: flags and the effective reason (ADR-0043).
_UPDATE_ITEM_JEOPARDY_SOURCES = (
    "UPDATE orchestration_plan_item SET step_timer_jeopardy = %s, "
    "slippage_jeopardy = %s, hold_jeopardy = %s, fallout_jeopardy = %s, "
    "jeopardy_reason = %s, updated_at = now() WHERE id = %s"
)

# --------------------------------------------------------------------------
# Manual-task SQL (add-capability-registry — design §3.3/§6/§8)
# --------------------------------------------------------------------------
# Every filter/sort/compare field is a typed column (``state``,
# ``plan_item_id``, ``product_order_id``, ``capability``, timestamps);
# ``characteristics`` and ``completion_data`` are jsonb and never appear in a
# WHERE or ORDER BY predicate (TM-ORCH-09 / DSQL rule 5). Values are always
# bound parameters; the guarded UPDATEs land only on the expected state
# (rowcount 0 is the caller's no-op or 409).

_MANUAL_TASK_COLUMNS: tuple[str, ...] = (
    "id",
    "plan_item_id",
    "plan_id",
    "product_order_id",
    "service_order_id",
    "service_order_item_id",
    "site_id",
    "capability",
    "state",
    "characteristics",
    "completed_at",
    "completed_by",
    "created_at",
    "updated_at",
)
#: Manual-task insert: ``id`` may be pre-generated by the create-manual-task
#: transition (which writes the ``manual_task_id`` pointer first); the
#: timestamps are supplied explicitly by the repository so the row is fully
#: populated on insert (same ``now()`` instant for created/updated).
_INSERT_MANUAL_TASK = (
    "INSERT INTO orchestration_manual_task "
    "(id, plan_item_id, plan_id, product_order_id, service_order_id, "
    "service_order_item_id, site_id, capability, state, characteristics, "
    "created_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, %s, %s)"
)
_SELECT_MANUAL_TASK_BY_ID = select_from(
    _MANUAL_TASK_COLUMNS, "orchestration_manual_task", where=("id = %s",)
)
_MANUAL_TASK_LIST_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "product_order_id": "product_order_id = %s",
    "capability": "capability = %s",
}
_MANUAL_TASK_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "product_order_id",
    "capability",
)
#: The contract ordering (design §6): newest first, id as the deterministic
#: tie-breaker.
_MANUAL_TASK_LIST_ORDER_BY: tuple[str, ...] = ("created_at DESC", "id DESC")

#: The completion command's guarded task UPDATE (``WHERE state='open'``
#: bound as a parameter): rowcount 0 ⇒ the task is no longer open → 409.
_COMPLETE_MANUAL_TASK = (
    "UPDATE orchestration_manual_task "
    "SET state = 'completed', completed_at = now(), completed_by = %s, "
    "updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The guarded cancel of the open task for a plan item (pre-PONR cancel,
#: skip, timeout fallout — exact complementary states). Rowcount 0 is a
#: no-op (no open task to cancel).
_CANCEL_OPEN_MANUAL_TASK_FOR_ITEM = (
    "UPDATE orchestration_manual_task "
    "SET state = 'cancelled', updated_at = now() "
    "WHERE plan_item_id = %s AND state = %s"
)
#: The amend re-entry's characteristics refresh on the open task (rowcount 0
#: is a no-op when there is no open task).
_UPDATE_OPEN_MANUAL_TASK_CHARACTERISTICS = (
    "UPDATE orchestration_manual_task "
    "SET characteristics = %s, updated_at = now() "
    "WHERE plan_item_id = %s AND state = %s"
)
#: The create-manual-task transition: ``running → waiting`` setting the
#: ``manual_task_id`` pointer, conditional on the item still being running
#: (rowcount 0 ⇒ the item changed concurrently → skipped).
_TRANSITION_ITEM_TO_WAITING_MANUAL = (
    "UPDATE orchestration_plan_item "
    "SET state = 'waiting', manual_task_id = %s, "
    "state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The completion command's guarded item UPDATE: ``waiting → completed``,
#: storing ``completion_data`` (bound parameter, never logged) and the
#: monotonic ``past_ponr`` fact (``past_ponr = past_ponr OR %s`` — the item's
#: ``ponr`` fact is read in the same transaction and bound, so a False can
#: never clear an already-crossed fact).
_SELECT_ITEM_PONR_BY_ID = "SELECT ponr FROM orchestration_plan_item WHERE id = %s"
_COMPLETE_ITEM_FROM_MANUAL = (
    "UPDATE orchestration_plan_item "
    "SET state = 'completed', past_ponr = past_ponr OR %s, "
    "completion_data = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)

_FALLOUT_COLUMNS: tuple[str, ...] = (
    "id",
    "plan_id",
    "item_id",
    "product_order_id",
    "service_order_id",
    "state",
    "failure_reason",
    "failure_code",
    "attempts",
    "payload",
    "last_action",
    "action_comment",
    "resolved_at",
    "created_at",
    "updated_at",
)
_INSERT_FALLOUT_TASK = (
    "INSERT INTO orchestration_fallout_task "
    "(id, plan_id, item_id, product_order_id, service_order_id, state, "
    "failure_reason, failure_code, attempts, payload) "
    "VALUES (%s, %s, %s, %s, %s, 'open', %s, %s, %s, %s)"
)
_SELECT_FALLOUT_TASK_BY_ID = select_from(
    _FALLOUT_COLUMNS, "orchestration_fallout_task", where=("id = %s",)
)
_RESOLVE_FALLOUT_TASK = (
    "UPDATE orchestration_fallout_task "
    "SET state = %s, last_action = %s, action_comment = %s, "
    "resolved_at = now(), updated_at = now() "
    "WHERE id = %s"
)

_REVISION_COLUMNS: tuple[str, ...] = (
    "id",
    "plan_id",
    "generation",
    "revision_ref",
    "diff",
    "outcome",
    "rejection_report",
    "created_at",
)
_INSERT_REVISION = (
    "INSERT INTO orchestration_plan_revision "
    "(id, plan_id, generation, revision_ref, diff, outcome, rejection_report) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_REVISIONS_FOR_PLAN = select_from(
    _REVISION_COLUMNS,
    "orchestration_plan_revision",
    where=("plan_id = %s",),
    order_by=("created_at",),
)

_STATUS_COLUMNS: tuple[str, ...] = (
    "product_order_id",
    "service_order_id",
    "plan_id",
    "state",
    "jeopardy",
    "items_total",
    "items_completed",
    "items_running",
    "items_pending",
    "items_failed",
    "last_signal",
    "last_reported_at",
    "updated_at",
)
#: The roll-up projection upsert (DSQL supports ``INSERT … ON CONFLICT``):
#: one row per product order, overwritten with the freshly derived counters.
_UPSERT_ORDER_STATUS = (
    "INSERT INTO orchestration_order_status "
    "(product_order_id, service_order_id, plan_id, state, jeopardy, "
    "items_total, items_completed, items_running, items_pending, items_failed, "
    "last_signal, last_reported_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (product_order_id) DO UPDATE SET "
    "service_order_id = EXCLUDED.service_order_id, "
    "plan_id = EXCLUDED.plan_id, "
    "state = EXCLUDED.state, "
    "jeopardy = EXCLUDED.jeopardy, "
    "items_total = EXCLUDED.items_total, "
    "items_completed = EXCLUDED.items_completed, "
    "items_running = EXCLUDED.items_running, "
    "items_pending = EXCLUDED.items_pending, "
    "items_failed = EXCLUDED.items_failed, "
    "last_signal = EXCLUDED.last_signal, "
    "last_reported_at = EXCLUDED.last_reported_at, "
    "updated_at = now()"
)
_SELECT_ORDER_STATUS_BY_PRODUCT_ORDER = select_from(
    _STATUS_COLUMNS,
    "orchestration_order_status",
    where=("product_order_id = %s",),
)

# --------------------------------------------------------------------------
# Collection queries (task 4.2 — the TMF701 read surface)
# --------------------------------------------------------------------------
# Fixed condition literals per filter (the values are always parameters —
# TM-ORCH-09); ``fields=`` is **not** applied here — it is a post-query
# projection in the read handlers and never reaches the SQL text. The
# count/select/order-by statements are composed by ``_list_page`` through
# ``count_from`` / ``select_from`` (the fragments below stay fixed literals).

_PLAN_LIST_CONDITIONS: dict[str, str] = {
    "product_order_id": "product_order_id = %s",
    "service_order_id": "service_order_id = %s",
    "state": "state = %s",
}
_PLAN_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "product_order_id",
    "service_order_id",
    "state",
)

_ITEM_LIST_CONDITIONS: dict[str, str] = {
    "plan_id": "plan_id = %s",
    "product_order_id": "product_order_id = %s",
    "state": "state = %s",
    "site_id": "site_id = %s",
}
_ITEM_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "plan_id",
    "product_order_id",
    "state",
    "site_id",
)

# --------------------------------------------------------------------------
# Sweeper queries (task 6.8 — the reconciliation function)
# --------------------------------------------------------------------------
# ``state = ANY(%s)`` / ``IS NULL`` conditions (the fake executor and DSQL both
# support them); the values are always parameters.

#: The in-flight items (running or waiting) — the jeopardy raise/clear scan.
_SELECT_INFLIGHT_ITEMS = select_from(
    _ITEM_COLUMNS,
    "orchestration_plan_item",
    where=("state = ANY(%s)",),
    order_by=("created_at",),
)
#: The items currently in jeopardy — the jeopardy clear scan.
_SELECT_JEOPARDY_ITEMS = select_from(
    _ITEM_COLUMNS,
    "orchestration_plan_item",
    where=("jeopardy = %s",),
    order_by=("created_at",),
)
#: The running items with no confirmed execution (``execution_arn`` is null —
#: the D3 safety net: the coordinator marked them running but the start was
#: never confirmed).
_SELECT_UNCONFIRMED_RUNNING = select_from(
    _ITEM_COLUMNS,
    "orchestration_plan_item",
    where=("state = %s", "execution_arn IS NULL"),
    order_by=("created_at",),
)

_FALLOUT_LIST_CONDITIONS: dict[str, str] = {
    "product_order_id": "product_order_id = %s",
    "state": "state = %s",
}
_FALLOUT_LIST_CONDITION_ORDER: tuple[str, ...] = ("product_order_id", "state")

# --------------------------------------------------------------------------
# Audit-history queries (add-entity-audit-trail — the read surface)
# --------------------------------------------------------------------------
# Fixed condition literals per filter (the values are always parameters —
# TM-ORCH-09); ``fields=`` is **not** applied here — it is a post-query
# projection in the read handler and never reaches the SQL text. The
# ``(entity_type, entity_id, recorded_at)`` ASYNC index serves the entity +
# time-window query; ``action``/``actor_id``/``actor_type`` are predicates
# over that scan (fine at showcase volumes); the ``(order_id, recorded_at)``
# index backs the ``orderId`` filter.

_AUDIT_COLUMNS: tuple[str, ...] = (
    "id",
    "entity_type",
    "entity_id",
    "order_id",
    "action",
    "actor_id",
    "actor_type",
    "correlation_id",
    "old_values",
    "new_values",
    "context",
    "recorded_at",
)
_AUDIT_LIST_CONDITIONS: dict[str, str] = {
    "entity_id": "entity_id = %s",
    "entity_type": "entity_type = %s",
    "action": "action = %s",
    "actor_id": "actor_id = %s",
    "actor_type": "actor_type = %s",
    "order_id": "order_id = %s",
    "recorded_at_from": "recorded_at >= %s",
    "recorded_at_to": "recorded_at <= %s",
}
_AUDIT_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "entity_id",
    "entity_type",
    "action",
    "actor_id",
    "actor_type",
    "order_id",
    "recorded_at_from",
    "recorded_at_to",
)
#: ``recorded_at`` descending — the trail reads newest first (the sort key the
#: entity index serves via a backward scan; no DESC on the index key, m-0756).


def _where_and_params(
    conditions: dict[str, str],
    condition_order: tuple[str, ...],
    values: dict[str, Any],
) -> tuple[tuple[str, ...] | None, tuple[Any, ...]]:
    """The fixed-literal WHERE fragments plus their bound values for the active
    filters (only the supplied values appear as parameters)."""
    active = [key for key in condition_order if values.get(key) is not None]
    fragments = tuple(conditions[key] for key in active)
    params: tuple[Any, ...] = tuple(values[key] for key in active)
    return fragments or None, params


def _list_page(
    conn: Executor,
    *,
    table: str,
    columns: tuple[str, ...],
    conditions: dict[str, str],
    condition_order: tuple[str, ...],
    values: dict[str, Any],
    order_by: tuple[str, ...],
    offset: int,
    limit: int,
    row_mapper: Any,
) -> tuple[int, list[dict[str, Any]]]:
    """One page plus the total count for a filtered collection — composed
    through ``count_from`` / ``select_from`` (validated identifiers, fixed
    condition literals as fragments, values bound as ``%s`` parameters)."""
    where, params = _where_and_params(conditions, condition_order, values)

    count_rows = _rows_of(conn.execute(count_from(table, where=where), params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                columns,
                table,
                where=where,
                order_by=order_by,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [row_mapper(row) for row in rows]


def list_plans(
    conn: Executor,
    *,
    product_order_id: str | None = None,
    service_order_id: str | None = None,
    state: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the plan collection (newest first) plus the total count."""
    return _list_page(
        conn,
        table="orchestration_plan",
        columns=_PLAN_COLUMNS,
        conditions=_PLAN_LIST_CONDITIONS,
        condition_order=_PLAN_LIST_CONDITION_ORDER,
        values={
            "product_order_id": product_order_id,
            "service_order_id": service_order_id,
            "state": state,
        },
        order_by=("created_at DESC",),
        offset=offset,
        limit=limit,
        row_mapper=_plan_from_row,
    )


def list_items(
    conn: Executor,
    *,
    plan_id: str | None = None,
    product_order_id: str | None = None,
    state: str | None = None,
    site_id: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the plan-item collection (build order) plus the total."""
    return _list_page(
        conn,
        table="orchestration_plan_item",
        columns=_ITEM_COLUMNS,
        conditions=_ITEM_LIST_CONDITIONS,
        condition_order=_ITEM_LIST_CONDITION_ORDER,
        values={
            "plan_id": plan_id,
            "product_order_id": product_order_id,
            "state": state,
            "site_id": site_id,
        },
        order_by=("created_at",),
        offset=offset,
        limit=limit,
        row_mapper=_item_from_row,
    )


def list_manual_tasks(
    conn: Executor,
    *,
    state: str | None = None,
    product_order_id: str | None = None,
    capability: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the manual-task collection (``created_at DESC, id DESC``)
    plus the total count. Filters are typed columns only (``state``,
    ``product_order_id``, ``capability``)."""
    return _list_page(
        conn,
        table="orchestration_manual_task",
        columns=_MANUAL_TASK_COLUMNS,
        conditions=_MANUAL_TASK_LIST_CONDITIONS,
        condition_order=_MANUAL_TASK_LIST_CONDITION_ORDER,
        values={
            "state": state,
            "product_order_id": product_order_id,
            "capability": capability,
        },
        order_by=_MANUAL_TASK_LIST_ORDER_BY,
        offset=offset,
        limit=limit,
        row_mapper=_manual_task_from_row,
    )


def count_manual_tasks(
    conn: Executor,
    *,
    state: str | None = None,
    product_order_id: str | None = None,
    capability: str | None = None,
) -> int:
    """The total number of manual tasks matching the typed filters."""
    where, params = _where_and_params(
        _MANUAL_TASK_LIST_CONDITIONS,
        _MANUAL_TASK_LIST_CONDITION_ORDER,
        {
            "state": state,
            "product_order_id": product_order_id,
            "capability": capability,
        },
    )
    count_rows = _rows_of(
        conn.execute(count_from("orchestration_manual_task", where=where), params)
    )
    return int(count_rows[0][0]) if count_rows else 0


def list_inflight_items(conn: Executor) -> list[dict[str, Any]]:
    """The running + waiting items (the sweeper's jeopardy scan)."""
    return [
        _item_from_row(row)
        for row in _rows_of(
            conn.execute(_SELECT_INFLIGHT_ITEMS, (["running", "waiting"],))
        )
    ]


def list_jeopardy_items(conn: Executor) -> list[dict[str, Any]]:
    """The items currently in jeopardy (the sweeper's clear scan)."""
    return [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_JEOPARDY_ITEMS, (True,)))
    ]


def list_unconfirmed_running_items(conn: Executor) -> list[dict[str, Any]]:
    """The running items with no confirmed execution (``execution_arn`` null —
    the D3 safety net's re-invoke candidates)."""
    return [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_UNCONFIRMED_RUNNING, ("running",)))
    ]


def list_fallout_tasks(
    conn: Executor,
    *,
    product_order_id: str | None = None,
    state: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the fallout queue (newest first) plus the total count."""
    return _list_page(
        conn,
        table="orchestration_fallout_task",
        columns=_FALLOUT_COLUMNS,
        conditions=_FALLOUT_LIST_CONDITIONS,
        condition_order=_FALLOUT_LIST_CONDITION_ORDER,
        values={
            "product_order_id": product_order_id,
            "state": state,
        },
        order_by=("created_at DESC",),
        offset=offset,
        limit=limit,
        row_mapper=_fallout_from_row,
    )


def list_audit_records(
    conn: Executor,
    *,
    entity_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    actor_type: str | None = None,
    order_id: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the audit trail (``recorded_at`` descending) plus the
    total count (add-entity-audit-trail — the read surface). Every filter is
    a bound parameter over a fixed condition literal; ``fields=`` is a
    post-query projection in the read handler, never a SQL fragment."""
    return _list_page(
        conn,
        table="orchestration_audit_record",
        columns=_AUDIT_COLUMNS,
        conditions=_AUDIT_LIST_CONDITIONS,
        condition_order=_AUDIT_LIST_CONDITION_ORDER,
        values={
            "entity_id": entity_id,
            "entity_type": entity_type,
            "action": action,
            "actor_id": actor_id,
            "actor_type": actor_type,
            "order_id": order_id,
            "recorded_at_from": created_from,
            "recorded_at_to": created_to,
        },
        order_by=("recorded_at DESC",),
        offset=offset,
        limit=limit,
        row_mapper=_audit_from_row,
    )


# --------------------------------------------------------------------------
# Command guards (task 4.4 — conditional UPDATEs; rowcount 0 ⇒ a concurrent
# actor won the race and the caller treats it as a no-op or a 409)
# --------------------------------------------------------------------------

#: The revision-generation increment, OCC-guarded on the expected generation
#: (rowcount 0 ⇒ a concurrent amendment changed the generation — the caller
#: raises a retryable serialization conflict so the whole transaction retries).
_INCREMENT_PLAN_GENERATION = (
    "UPDATE orchestration_plan SET generation = %s, updated_at = now() "
    "WHERE id = %s AND generation = %s"
)

#: The fallout retry: ``fallout → running`` with the new attempt, conditional
#: on the item still being in fallout (rowcount 0 ⇒ someone else already
#: retried it). ``last_error`` clears (a retry starts clean).
#:
#: The execution stamp (``execution_arn`` + ``execution_name``) is cleared
#: ONLY when the previous execution has ENDED (LEG3 / m-1255-era deploy
#: smoke). The sweeper's D3 safety net re-invokes ``running`` items whose
#: ``execution_arn`` is null (an *unconfirmed* start); if the dead execution's
#: ARN is left stamped, the retried item is invisible to that query, so a
#: retry whose re-invoke degrades to a logged no-op (the router's, m-1244 — no
#: ``GALAXY_PLAN_ITEM_FUNCTION_ARN`` / ``InvokeFunction``) is never reconciled
#: and the item bricks in ``running``. The fresh execution's ``load-context``
#: re-stamps the ARN + name on start (``update_item_execution``).
#:
#: The stamp is NOT cleared when the execution is still ALIVE (the item carries
#: an active ``callback_id`` — the wait-for-operator retry leg): that execution
#: self-heals the retry in place (``_run_retry``) and never re-runs
#: ``load-context``, so clearing its ARN would leave a ``running`` item with a
#: null stamp that the sweeper reads as an unconfirmed start and re-invokes as
#: a SECOND named execution while the first is still live. The control callback
#: (``callback_id``) is never cleared on either leg — the retry routes through
#: it (``_send_control_callback``).
_RETRY_ITEM = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, attempt = %s, last_error = %s, "
    "state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)

#: The same retry, also clearing the execution stamp (the execution-ended leg;
#: see the ``_RETRY_ITEM`` note).
_RETRY_ITEM_CLEAR_STAMP = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, attempt = %s, last_error = %s, "
    "execution_arn = NULL, execution_name = NULL, "
    "state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)

#: The fallout skip: ``fallout → skipped``, conditional on the item still
#: being in fallout (the coordinator makes dependents eligible from the
#: committed row — skip satisfies a dependency edge).
_SKIP_ITEM = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)

#: The cancellation's in-transaction pending cancel: ``pending → cancelled``,
#: conditional on the item still being pending (an item that started since
#: the plan was loaded is not cancelled in place — it takes the control-
#: callback path).
_CANCEL_PENDING_ITEM = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)


def increment_plan_generation(conn: Executor, plan_id: str, *, generation: int) -> bool:
    """OCC-guarded generation increment: returns ``True`` when the UPDATE
    landed (the expected generation still held), ``False`` on a concurrent
    change (the caller retries the whole transaction)."""
    cursor = conn.execute(
        _INCREMENT_PLAN_GENERATION, (generation, plan_id, generation - 1)
    )
    return bool(getattr(cursor, "rowcount", 1))


def retry_item(
    conn: Executor, item_id: str, *, attempt: int, clear_execution_stamp: bool = True
) -> bool:
    """The conditional fallout retry (``fallout → running``, attempt set,
    ``last_error`` cleared). Returns ``False`` (rowcount 0) when the item is no
    longer in fallout — the caller answers 409.

    ``clear_execution_stamp`` controls whether the execution stamp
    (``execution_arn``/``execution_name``) is cleared, and MUST reflect whether
    the previous execution has ended (see the ``_RETRY_ITEM`` note):

    - ``True`` (the execution ENDED — the operator-retry core in ``commands``
      when the item carries no active ``callback_id``): the stamp clears so the
      sweeper's unconfirmed-running query (``execution_arn IS NULL``) can
      reconcile the retried item (LEG3). The fresh execution's ``load-context``
      re-stamps the ARN + name on start.
    - ``False`` (the execution is ALIVE — the wait-for-operator self-heal leg
      in ``item_execution._run_retry``): the stamp is kept, so the live
      execution is not read as an unconfirmed start and re-invoked as a second
      named execution."""
    sql = _RETRY_ITEM_CLEAR_STAMP if clear_execution_stamp else _RETRY_ITEM
    cursor = conn.execute(sql, ("running", attempt, None, item_id, "fallout"))
    return bool(getattr(cursor, "rowcount", 1))


def skip_item(conn: Executor, item_id: str) -> bool:
    """The conditional fallout skip (``fallout → skipped``). Returns
    ``False`` when the item is no longer in fallout — the caller answers
    409."""
    cursor = conn.execute(_SKIP_ITEM, ("skipped", item_id, "fallout"))
    return bool(getattr(cursor, "rowcount", 1))


def cancel_pending_item(conn: Executor, item_id: str) -> bool:
    """The conditional cancellation cancel (``pending → cancelled``,
    in-transaction — no execution exists yet). Returns ``False`` when the
    item is no longer pending (it started since the plan was loaded — the
    control-callback path owns it)."""
    cursor = conn.execute(_CANCEL_PENDING_ITEM, ("cancelled", item_id, "pending"))
    return bool(getattr(cursor, "rowcount", 1))


# --------------------------------------------------------------------------
# Row → dict mapping
# --------------------------------------------------------------------------


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _decode_jsonb(value: Any) -> Any:
    """Read tolerance for a jsonb column: psycopg returns a parsed Python
    object, while in-memory fakes may hand back the JSON text. ``None`` stays
    ``None``."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def _plan_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "service_order_id": str(row[1]),
        "product_order_id": str(row[2]),
        "state": str(row[3]),
        "generation": row[4],
        "jeopardy": bool(row[5]),
        "hold_reason": row[6],
        "cancellation_ref": row[7],
        "last_applied_revision_ref": row[8],
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
        # add-four-date-model (task 3.3): the plan snapshot — nullable
        # columns, legacy rows read None; product_dependencies is the opaque
        # jsonb edge list resolved in Python (never filtered in SQL).
        "acceptance_date": _iso(row[11]),
        "lead_time_days": row[12],
        "product_dependencies": _decode_jsonb(row[13]),
    }


def _item_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "plan_id": str(row[1]),
        "service_order_id": str(row[2]),
        "product_order_id": str(row[3]),
        "service_order_item_id": str(row[4]),
        "pattern_id": str(row[5]),
        "pattern_version": row[6],
        "step_id": str(row[7]),
        "step_name": row[8],
        "site_id": row[9],
        "input_fingerprint": row[10],
        "depends_on": row[11] if isinstance(row[11], list) else [],
        "state": str(row[12]),
        "ponr": bool(row[13]),
        "past_ponr": bool(row[14]),
        "attempt": row[15],
        "execution_generation": row[16],
        "started_execution_generation": row[17],
        "started_attempt": row[18],
        "execution_arn": row[19],
        "execution_name": row[20],
        "callback_id": row[21],
        "external_refs": row[22] if isinstance(row[22], dict) else {},
        "jeopardy": bool(row[23]),
        "jeopardy_raised_at": _iso(row[24]),
        "due_date": _iso(row[25]),
        "resume_state": row[26] if isinstance(row[26], dict) else None,
        "last_error": row[27],
        "state_changed_at": _iso(row[28]),
        "created_at": _iso(row[29]),
        "updated_at": _iso(row[30]),
        # add-entity-audit-trail: the item's build inputs (nullable jsonb —
        # pre-existing rows read None). NEVER read-exposed by any API
        # (threat-model §1); the coordinator's revision transaction reads it
        # to compute the revisionAmended per-field old/new pairs.
        "input_values": row[31] if isinstance(row[31], dict) else None,
        # add-capability-registry (design §3.3): indices 32-41 — the pinned
        # capability routing (NULL for fixed-system/pre-existing rows), the
        # manual-task pointer and the completion data (jsonb, confined to this
        # table; never logged or published).
        "capability_name": row[32],
        "adapter_kind": row[33],
        "adapter_id": str(row[34]) if row[34] is not None else None,
        "routing_rule_id": str(row[35]) if row[35] is not None else None,
        "resolved_system_id": row[36],
        "resolved_operation": row[37],
        "resolved_completion_mode": row[38],
        "resolved_at": _iso(row[39]),
        "manual_task_id": str(row[40]) if row[40] is not None else None,
        "completion_data": row[41] if isinstance(row[41], dict) else None,
        # add-four-date-model (task 3.3): the four dates, SLA basis + source,
        # derived status/at-risk/overdue, the four jeopardy source flags and
        # the effective reason. Every column is nullable (no DEFAULT): a null
        # boolean reads as ``False`` (the legacy rows and the "not raised"
        # default), a null date/enum reads as ``None``.
        "product_order_item_id": (str(row[42]) if row[42] is not None else None),
        "requested_date": _iso(row[43]),
        "committed_date": _iso(row[44]),
        "forecast_date": _iso(row[45]),
        "actual_date": _iso(row[46]),
        "sla_basis_date": _iso(row[47]),
        "sla_basis_source": row[48],
        "at_risk": bool(row[49] or False),
        "overdue": bool(row[50] or False),
        "derived_status": row[51],
        "step_timer_jeopardy": bool(row[52] or False),
        "slippage_jeopardy": bool(row[53] or False),
        "hold_jeopardy": bool(row[54] or False),
        "fallout_jeopardy": bool(row[55] or False),
        "jeopardy_reason": row[56],
    }


def _manual_task_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map an ``orchestration_manual_task`` row (add-capability-registry,
    design §3.3/§6). ``characteristics`` is the jsonb snapshot list;
    completion data is deliberately absent (it lives only on the plan item)."""
    return {
        "id": str(row[0]),
        "plan_item_id": str(row[1]),
        "plan_id": str(row[2]),
        "product_order_id": str(row[3]),
        "service_order_id": str(row[4]),
        "service_order_item_id": str(row[5]),
        "site_id": row[6],
        "capability": str(row[7]),
        "state": str(row[8]),
        "characteristics": row[9] if isinstance(row[9], list) else [],
        "completed_at": _iso(row[10]),
        "completed_by": row[11],
        "created_at": _iso(row[12]),
        "updated_at": _iso(row[13]),
    }


def _fallout_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "plan_id": str(row[1]),
        "item_id": str(row[2]),
        "product_order_id": str(row[3]),
        "service_order_id": str(row[4]),
        "state": str(row[5]),
        "failure_reason": str(row[6]),
        "failure_code": row[7],
        "attempts": row[8],
        "payload": row[9] if isinstance(row[9], dict) else {},
        "last_action": row[10],
        "action_comment": row[11],
        "resolved_at": _iso(row[12]),
        "created_at": _iso(row[13]),
        "updated_at": _iso(row[14]),
    }


def _audit_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map an ``orchestration_audit_record`` row (add-entity-audit-trail).
    ``order_id`` is nullable text; the value maps are jsonb (dicts)."""
    return {
        "id": str(row[0]),
        "entity_type": str(row[1]),
        "entity_id": str(row[2]),
        "order_id": str(row[3]) if row[3] is not None else None,
        "action": str(row[4]),
        "actor_id": str(row[5]),
        "actor_type": str(row[6]),
        "correlation_id": str(row[7]),
        "old_values": row[8] if isinstance(row[8], dict) else {},
        "new_values": row[9] if isinstance(row[9], dict) else {},
        "context": row[10] if isinstance(row[10], dict) else {},
        "recorded_at": _iso(row[11]),
    }


def _revision_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "plan_id": str(row[1]),
        "generation": row[2],
        "revision_ref": str(row[3]),
        "diff": row[4] if isinstance(row[4], dict) else {},
        "outcome": str(row[5]),
        "rejection_report": row[6] if isinstance(row[6], dict) else None,
        "created_at": _iso(row[7]),
    }


def _status_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "product_order_id": str(row[0]),
        "service_order_id": str(row[1]),
        "plan_id": str(row[2]),
        "state": str(row[3]),
        "jeopardy": bool(row[4]),
        "items_total": row[5],
        "items_completed": row[6],
        "items_running": row[7],
        "items_pending": row[8],
        "items_failed": row[9],
        "last_signal": row[10],
        "last_reported_at": _iso(row[11]),
        "updated_at": _iso(row[12]),
    }


# --------------------------------------------------------------------------
# Plan work functions
# --------------------------------------------------------------------------


def insert_plan(
    conn: Executor,
    *,
    service_order_id: str,
    product_order_id: str,
    acceptance_date: datetime | None = None,
    lead_time_days: int | None = None,
    product_dependencies: list[dict[str, Any]] | None = None,
) -> str:
    """Insert the plan for a service order in state ``active``; return its id.

    ``UNIQUE (service_order_id)`` (m-1119) is the one-plan-per-service-order
    backstop: a duplicate creation raises ``psycopg.errors.UniqueViolation`` —
    **non-retryable by design**: the caller rolls back, loads the original
    plan (:func:`load_plan_by_service_order`) and returns the original result.
    The outbox row of the losing transaction rolls back with it (no second
    event).

    add-four-date-model (task 3.3): ``acceptance_date`` is the product
    order's creationDate, ``lead_time_days`` the resolved lead-time snapshot
    and ``product_dependencies`` the opaque jsonb edge snapshot — all
    nullable and omitted (NULL) by the pre-four-date callers."""
    plan_id = str(uuid.uuid4())
    dependencies = (
        json.dumps(product_dependencies) if product_dependencies is not None else None
    )
    conn.execute(
        _INSERT_PLAN,
        (
            plan_id,
            service_order_id,
            product_order_id,
            acceptance_date,
            lead_time_days,
            dependencies,
        ),
    )
    return plan_id


def load_plan(conn: Executor, plan_id: str) -> dict[str, Any] | None:
    """Load one plan by its id, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_PLAN_BY_ID, (plan_id,)))
    if not rows:
        return None
    return _plan_from_row(rows[0])


def load_plan_by_service_order(
    conn: Executor, service_order_id: str
) -> dict[str, Any] | None:
    """The plan for a service order (the duplicate-trigger path loads the
    original plan and returns it)."""
    rows = _rows_of(conn.execute(_SELECT_PLAN_BY_SERVICE_ORDER, (service_order_id,)))
    if not rows:
        return None
    return _plan_from_row(rows[0])


def load_plan_by_product_order(
    conn: Executor, product_order_id: str
) -> dict[str, Any] | None:
    """The plan for a product order (the amendment branch resolves the
    original product order → its plan; the ``product_order_id`` async index
    serves the lookup). Returns the first match — one plan per service order,
    and a product order maps to one service order (the walking skeleton)."""
    rows = _rows_of(conn.execute(_SELECT_PLAN_BY_PRODUCT_ORDER, (product_order_id,)))
    if not rows:
        return None
    return _plan_from_row(rows[0])


def update_plan_state(
    conn: Executor, plan_id: str, *, state: str, jeopardy: bool
) -> None:
    """Plan-row roll-up update (state + rolled-up jeopardy flag). The caller
    validated the transition against :mod:`orchestration.domain` and runs it
    in its **own small transaction** — the plan row is the OCC hot spot
    (design › Data model); aggregates are derived from the item rows, never
    accumulated here."""
    conn.execute(_UPDATE_PLAN_STATE, (state, jeopardy, plan_id))


def set_plan_hold(
    conn: Executor, plan_id: str, *, state: str, hold_reason: str | None
) -> None:
    """Hold/unhold the plan (``state`` ``active`` ↔ ``hold``; ``hold_reason``
    is set on hold and cleared (None) on unhold — the caller validated the
    state guard)."""
    conn.execute(_UPDATE_PLAN_HOLD, (state, hold_reason, plan_id))


def set_plan_cancellation_ref(
    conn: Executor, plan_id: str, *, cancellation_ref: str
) -> None:
    """Record the traceable cancellation request on the plan (design › D8)."""
    conn.execute(_UPDATE_PLAN_CANCELLATION_REF, (cancellation_ref, plan_id))


def update_plan_snapshot(
    conn: Executor,
    plan_id: str,
    *,
    acceptance_date: datetime | None,
    lead_time_days: int | None,
    product_dependencies: list[dict[str, Any]] | None,
) -> None:
    """Write the plan snapshot (add-four-date-model, task 3.3): the acceptance
    anchor, the lead-time snapshot and the opaque jsonb product dependency
    edge snapshot. The caller diffs the computed snapshot against the stored
    row and calls this only when a value changed; every value is a bound
    parameter, NULL when None."""
    dependencies = (
        json.dumps(product_dependencies) if product_dependencies is not None else None
    )
    conn.execute(
        _UPDATE_PLAN_SNAPSHOT,
        (acceptance_date, lead_time_days, dependencies, plan_id),
    )


def compare_and_set_revision_ref(
    conn: Executor, plan_id: str, *, revision_ref: str
) -> bool:
    """The revision-dedupe compare-and-set on
    ``last_applied_revision_ref``.

    Returns ``True`` when the ref was applied (the UPDATE landed), ``False``
    when the plan already carries that ref — a redelivered revision
    notification changes nothing (design › D8; the ``(plan_id, revision_ref)``
    unique index on :func:`insert_revision` is the backstop).
    """
    cursor = conn.execute(
        _UPDATE_PLAN_REVISION_REF, (revision_ref, plan_id, revision_ref)
    )
    return bool(getattr(cursor, "rowcount", 1))


# --------------------------------------------------------------------------
# Plan-item work functions
# --------------------------------------------------------------------------


def insert_item(
    conn: Executor,
    *,
    plan_id: str,
    service_order_id: str,
    product_order_id: str,
    service_order_item_id: str,
    pattern_id: str,
    pattern_version: int,
    step_id: str,
    step_name: str | None,
    site_id: str | None,
    depends_on: list[str],
    ponr: bool,
    due_date: datetime | None = None,
    input_fingerprint: str | None = None,
    input_values: dict[str, Any] | None = None,
    capability_name: str | None = None,
    adapter_kind: str | None = None,
    adapter_id: str | None = None,
    routing_rule_id: str | None = None,
    resolved_system_id: str | None = None,
    resolved_operation: str | None = None,
    resolved_completion_mode: str | None = None,
    resolved_at: datetime | None = None,
    product_order_item_id: str | None = None,
    requested_date: datetime | None = None,
    committed_date: datetime | None = None,
    forecast_date: datetime | None = None,
    actual_date: datetime | None = None,
    sla_basis_date: datetime | None = None,
    sla_basis_source: str | None = None,
    at_risk: bool = False,
    overdue: bool = False,
    derived_status: str | None = None,
    step_timer_jeopardy: bool = False,
    slippage_jeopardy: bool = False,
    hold_jeopardy: bool = False,
    fallout_jeopardy: bool = False,
    jeopardy_reason: str | None = None,
) -> str:
    """Insert one plan item in state ``pending``; return its row id.

    ``depends_on`` is the opaque jsonb edge list (resolved in Python, never
    filtered in SQL); ``pattern_version`` is stamped from the published read
    at build time (an in-flight plan keeps its version — D1).
    ``input_fingerprint`` is the build-time input fingerprint (D8 change
    detection — m-1166) the amendment diff compares against: a **dedicated
    typed column**, written once by the builder and never overwritten. It is
    deliberately **not** stored in ``resume_state`` (that column is
    rollover-owned; a shared slot would force the rollover writer to
    merge-preserve a build-time key — the merge-vs-replace footgun the
    designer flagged). ``None`` is the defensive "not comparable" case.
    ``input_values`` is the item's build inputs, field-wise (add-entity-
    audit-trail, m-1555 item 3) — the same lifecycle as the fingerprint
    (the builder + the amendment expand-and-add write it; the amend leg
    refreshes it). ``None`` for a pre-existing row (no back-fill).

    The eight pinned capability-routing columns (add-capability-registry,
    design §3.3/§5.2) are passed by the plan-builder and amendment-add paths
    for capability-target items only and stay ``None`` for fixed-system
    items; they are written **only** here and never recomputed. The
    ``manual_task_id`` pointer and ``completion_data`` always start NULL (the
    manual-task transition and the completion command write them).

    add-four-date-model (task 3.3): the four-date / SLA-basis / derived-
    status / jeopardy-source columns are optional for the pre-four-date
    callers. ``due_date`` is retained as the **requested-date alias**: the
    canonical ``requested_date`` is written (falling back to ``due_date``
    for the delivered callers) into both ``due_date`` and ``requested_date``
    so the two can never drift."""
    item_id = str(uuid.uuid4())
    requested = requested_date if requested_date is not None else due_date
    conn.execute(
        _INSERT_ITEM,
        (
            item_id,
            plan_id,
            service_order_id,
            product_order_id,
            service_order_item_id,
            pattern_id,
            pattern_version,
            step_id,
            step_name,
            site_id,
            input_fingerprint,
            json.dumps(input_values) if input_values is not None else None,
            json.dumps(depends_on),
            ponr,
            requested,
            capability_name,
            adapter_kind,
            adapter_id,
            routing_rule_id,
            resolved_system_id,
            resolved_operation,
            resolved_completion_mode,
            resolved_at,
            None,  # manual_task_id — written only by the manual transition
            None,  # completion_data — written only by the completion command
            product_order_item_id,
            requested,
            committed_date,
            forecast_date,
            actual_date,
            sla_basis_date,
            sla_basis_source,
            at_risk,
            overdue,
            derived_status,
            step_timer_jeopardy,
            slippage_jeopardy,
            hold_jeopardy,
            fallout_jeopardy,
            jeopardy_reason,
        ),
    )
    return item_id


def load_item(conn: Executor, item_id: str) -> dict[str, Any] | None:
    """Load one plan item by its id, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))
    if not rows:
        return None
    return _item_from_row(rows[0])


def load_items_for_plan(conn: Executor, plan_id: str) -> list[dict[str, Any]]:
    """The plan's items (the ready-item load): ``WHERE plan_id = %s`` only —
    the dependency edges are resolved in Python (:mod:`orchestration.domain`
    computes the ready set), never in SQL."""
    return [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_ITEMS_FOR_PLAN, (plan_id,)))
    ]


def start_item(
    conn: Executor, item_id: str, *, execution_generation: int, attempt: int
) -> bool:
    """The **conditional start**: ``UPDATE … SET state='running',
    started_execution_generation=…, started_attempt=… WHERE id = %s AND
    state='pending'``.

    Returns ``True`` when this call started the item; ``False`` (rowcount 0)
    means someone else already started it — the caller treats that as a
    no-op, so a lost OCC race degrades to a recovered duplicate, never a
    doubled item (design › Data model / OCC).
    """
    cursor = conn.execute(
        _START_ITEM, (execution_generation, attempt, item_id, "pending")
    )
    return bool(getattr(cursor, "rowcount", 1))


def update_item_state(
    conn: Executor,
    item_id: str,
    *,
    state: str,
    past_ponr: bool = False,
    last_error: str | None = None,
) -> None:
    """Item state update with the **monotonic ``past_ponr`` true-only guard**
    (``past_ponr = past_ponr OR %s`` — an already-crossed fact is never
    cleared). ``last_error`` is the redacted failure reason (None clears it —
    a retry starts clean). The caller validated the transition against
    :mod:`orchestration.domain`."""
    conn.execute(_UPDATE_ITEM_STATE, (state, past_ponr, last_error, item_id))


def set_item_past_ponr(conn: Executor, item_id: str) -> None:
    """Persist the PONR fact **true-only** (monotonic — the ``OR`` guard can
    never clear an already-crossed fact) without changing the item's state.
    The coordinator's advance branch calls it when an item crosses its PONR
    (own PONR-flagged step completed, or a transitive ancestor's) — design ›
    Upstream reporting (Q5)."""
    conn.execute(_SET_ITEM_PAST_PONR, (True, item_id))


def update_item_execution(
    conn: Executor, item_id: str, *, execution_arn: str, execution_name: str
) -> None:
    """Stamp the execution's own ARN + name on the item (``load-context`` —
    the coordinator's control callbacks and the sweeper reconcile against
    these)."""
    conn.execute(_UPDATE_ITEM_EXECUTION, (execution_arn, execution_name, item_id))


def update_item_callback(conn: Executor, item_id: str, *, callback_id: str) -> None:
    """Record the item's active control-callback id (``invoke-system`` carries
    it to the hub; a wait re-entry refreshes it so control commands reach the
    fresh wait)."""
    conn.execute(_UPDATE_ITEM_CALLBACK, (callback_id, item_id))


def update_item_input_fingerprint(
    conn: Executor, item_id: str, *, input_fingerprint: str
) -> None:
    """Refresh the item's build-time ``input_fingerprint`` after an in-place
    amendment (the amend leg — D8): the item's build inputs are now the
    post-revision characteristics, so the next revision's diff compares against
    the amended fingerprint (not the stale build-time one)."""
    conn.execute(_UPDATE_ITEM_INPUT_FINGERPRINT, (input_fingerprint, item_id))


_UPDATE_ITEM_INPUT_VALUES = (
    "UPDATE orchestration_plan_item SET input_values = %s, "
    "updated_at = now() "
    "WHERE id = %s"
)


def update_item_input_values(
    conn: Executor, item_id: str, *, input_values: dict[str, Any]
) -> None:
    """Refresh the item's field-wise ``input_values`` after an in-place
    amendment (the amend leg — add-entity-audit-trail, m-1555 item 3): the
    **same lifecycle as the fingerprint**, so the next revision's
    ``revisionAmended`` diff compares against the amended inputs. A column
    write inside the existing refresh step (no new durable step)."""
    conn.execute(_UPDATE_ITEM_INPUT_VALUES, (json.dumps(input_values), item_id))


def update_item_external_refs(
    conn: Executor, item_id: str, *, external_refs: dict[str, Any]
) -> None:
    """Persist the opaque external refs returned by the hub. **The caller runs
    ``assert_no_secrets`` before this write** (TM-ORCH-06 — external-origin
    data)."""
    conn.execute(_UPDATE_ITEM_EXTERNAL_REFS, (json.dumps(external_refs), item_id))


def update_item_rollover(
    conn: Executor,
    item_id: str,
    *,
    resume_state: dict[str, Any],
    execution_generation: int,
    started_execution_generation: int,
) -> None:
    """The rollover persistence: ``resume_state`` (the phase the ``g+1``
    execution resumes from), the generation bump and ``started_execution_
    generation`` (so the sweeper does not re-invoke)."""
    conn.execute(
        _UPDATE_ITEM_ROLLOVER,
        (
            json.dumps(resume_state),
            execution_generation,
            started_execution_generation,
            item_id,
        ),
    )


def set_item_jeopardy(
    conn: Executor,
    item_id: str,
    *,
    jeopardy: bool,
    raised_at: datetime | None,
) -> None:
    """Raise or clear the item's jeopardy flag (without a state change);
    ``raised_at`` is set on a raise and cleared (None) on a clear."""
    conn.execute(_SET_ITEM_JEOPARDY, (jeopardy, raised_at, item_id))


def update_item_four_dates(
    conn: Executor,
    item_id: str,
    *,
    requested_date: datetime | None,
    committed_date: datetime | None,
    forecast_date: datetime | None,
    actual_date: datetime | None,
    sla_basis_date: datetime | None,
    sla_basis_source: str | None,
) -> None:
    """Write one plan item's full date/basis column set (add-four-date-model,
    task 3.3): the four dates, the SLA basis date and its source. The caller
    diffs the computed values against the stored row and calls this only when
    a value changed; every value is a bound parameter, NULL when None.
    ``due_date`` is the retained requested-date alias and is written with
    ``requested_date`` in lockstep."""
    conn.execute(
        _UPDATE_ITEM_FOUR_DATES,
        (
            requested_date,
            requested_date,
            committed_date,
            forecast_date,
            actual_date,
            sla_basis_date,
            sla_basis_source,
            item_id,
        ),
    )


def update_item_derived_status(
    conn: Executor,
    item_id: str,
    *,
    at_risk: bool,
    overdue: bool,
    derived_status: str | None,
) -> None:
    """Write one plan item's derived status/at-risk/overdue column set
    (add-four-date-model, task 3.3). The caller diffs the computed values
    against the stored row and calls this only when a value changed; every
    value is a bound parameter, NULL when None."""
    conn.execute(
        _UPDATE_ITEM_DERIVED_STATUS,
        (at_risk, overdue, derived_status, item_id),
    )


def update_item_jeopardy_sources(
    conn: Executor,
    item_id: str,
    *,
    step_timer_jeopardy: bool,
    slippage_jeopardy: bool,
    hold_jeopardy: bool,
    fallout_jeopardy: bool,
    jeopardy_reason: str | None,
) -> None:
    """Write one plan item's four jeopardy source flags and effective reason
    (add-four-date-model, task 3.3 / ADR-0043). The effective ``jeopardy``
    flag and ``jeopardy_raised_at`` stay owned by :func:`set_item_jeopardy`.
    The caller diffs the computed values against the stored row and calls
    this only when a value changed; every value is a bound parameter."""
    conn.execute(
        _UPDATE_ITEM_JEOPARDY_SOURCES,
        (
            step_timer_jeopardy,
            slippage_jeopardy,
            hold_jeopardy,
            fallout_jeopardy,
            jeopardy_reason,
            item_id,
        ),
    )


# --------------------------------------------------------------------------
# Manual-task work functions (add-capability-registry — design §6/§7/§8)
# --------------------------------------------------------------------------


def insert_manual_task(
    conn: Executor,
    *,
    task_id: str | None = None,
    plan_item_id: str,
    plan_id: str,
    product_order_id: str,
    service_order_id: str,
    service_order_item_id: str,
    site_id: str | None,
    capability: str,
    characteristics: list[dict[str, Any]],
) -> str:
    """Insert an ``open`` manual task for a plan item; return its id.

    The create-manual-task transition may pass a pre-generated ``task_id`` (it
    writes the item's ``manual_task_id`` pointer in the same transaction and
    must use the same id); otherwise one is generated here. ``characteristics``
    is the order item's snapshot — **the caller runs ``assert_no_secrets``
    before this write** (threat-model I-4). ``orchestration_manual_task_open_uk``
    (partial unique, ``WHERE state = 'open'``) is the one-open-task-per-item
    backstop: a second open task raises ``psycopg.errors.UniqueViolation``
    (non-retryable; the caller reuses the existing open task)."""
    manual_task_id = task_id if task_id is not None else str(uuid.uuid4())
    now = datetime.now(UTC)
    conn.execute(
        _INSERT_MANUAL_TASK,
        (
            manual_task_id,
            plan_item_id,
            plan_id,
            product_order_id,
            service_order_id,
            service_order_item_id,
            site_id,
            capability,
            json.dumps(characteristics),
            now,
            now,
        ),
    )
    return manual_task_id


def load_manual_task(conn: Executor, task_id: str) -> dict[str, Any] | None:
    """Load one manual task by its id, or None when unknown (the audit read's
    entity-exists probe for ``manualTask`` entries)."""
    rows = _rows_of(conn.execute(_SELECT_MANUAL_TASK_BY_ID, (task_id,)))
    if not rows:
        return None
    return _manual_task_from_row(rows[0])


def complete_manual_task_row(
    conn: Executor, task_id: str, *, completed_by: str
) -> bool:
    """The guarded completion UPDATE (``WHERE id = %s AND state = %s`` with
    ``'open'`` bound): sets ``completed``, ``completed_at`` and
    ``completed_by``. Returns ``True`` when the UPDATE landed (rowcount 1) and
    ``False`` (rowcount 0) when the task is no longer open — the caller
    answers 409 and rolls the whole transaction back."""
    cursor = conn.execute(_COMPLETE_MANUAL_TASK, (completed_by, task_id, "open"))
    return bool(getattr(cursor, "rowcount", 1))


def cancel_open_manual_task_for_item(conn: Executor, plan_item_id: str) -> bool:
    """Cancel the item's OPEN manual task (``WHERE plan_item_id = %s AND
    state = %s`` with ``'open'`` bound). Returns ``True`` when a task was
    cancelled, ``False`` (rowcount 0) when there is no open task (a no-op —
    the item cancel/fallout/skip may run after the task was completed)."""
    cursor = conn.execute(_CANCEL_OPEN_MANUAL_TASK_FOR_ITEM, (plan_item_id, "open"))
    return bool(getattr(cursor, "rowcount", 1))


def update_open_manual_task_characteristics(
    conn: Executor,
    plan_item_id: str,
    *,
    characteristics: list[dict[str, Any]],
) -> bool:
    """Refresh the characteristics snapshot of the item's OPEN manual task
    (the amend re-entry — no new task, no event). **The caller runs
    ``assert_no_secrets`` before this write.** Returns ``True`` when a task
    was updated, ``False`` (rowcount 0) when there is no open task."""
    cursor = conn.execute(
        _UPDATE_OPEN_MANUAL_TASK_CHARACTERISTICS,
        (json.dumps(characteristics), plan_item_id, "open"),
    )
    return bool(getattr(cursor, "rowcount", 1))


def transition_item_to_waiting_manual(
    conn: Executor, item_id: str, task_id: str
) -> bool:
    """The guarded ``running → waiting`` transition (``WHERE id = %s AND
    state = %s`` with ``'running'`` bound) that sets the item's
    ``manual_task_id`` pointer. Returns ``True`` when the UPDATE landed;
    ``False`` (rowcount 0) when the item is not running — the create-manual-task
    step returns ``{"skipped": True}`` and writes no task or event."""
    cursor = conn.execute(
        _TRANSITION_ITEM_TO_WAITING_MANUAL, (task_id, item_id, "running")
    )
    return bool(getattr(cursor, "rowcount", 1))


def complete_item_from_manual(
    conn: Executor,
    item_id: str,
    *,
    completion_data: dict[str, Any],
) -> bool:
    """The completion command's guarded item UPDATE: ``waiting → completed``
    (``WHERE id = %s AND state = %s`` with ``'waiting'`` bound), storing
    ``completion_data`` (bound parameter, never logged or published) and the
    monotonic ``past_ponr`` fact (``past_ponr = past_ponr OR %s`` with the
    item's ``ponr`` flag read in the same transaction — a pre-PONR item stays
    false, an already-crossed fact is never cleared).

    Returns ``True`` when the UPDATE landed; ``False`` (rowcount 0) when the
    item is not waiting — the caller answers 409 and the whole transaction
    (including the task completion) rolls back."""
    ponr_rows = _rows_of(conn.execute(_SELECT_ITEM_PONR_BY_ID, (item_id,)))
    ponr = bool(ponr_rows[0][0]) if ponr_rows else False
    cursor = conn.execute(
        _COMPLETE_ITEM_FROM_MANUAL,
        (ponr, json.dumps(completion_data), item_id, "waiting"),
    )
    return bool(getattr(cursor, "rowcount", 1))


# --------------------------------------------------------------------------
# Fallout-task work functions
# --------------------------------------------------------------------------


def insert_fallout_task(
    conn: Executor,
    *,
    plan_id: str,
    item_id: str,
    product_order_id: str,
    service_order_id: str,
    failure_reason: str,
    failure_code: str | None,
    attempts: int,
    payload: dict[str, Any],
) -> str:
    """Insert an ``open`` fallout task; return its row id.

    **Partial-unique aware:** ``orchestration_fallout_task_open_uk`` enforces
    one open task per item — a second open task for the same item raises
    ``psycopg.errors.UniqueViolation`` (non-retryable; the caller resolves it
    against the existing open task). ``payload`` is redacted at write time
    (``assert_no_secrets`` ran before this call — TM-ORCH-06).
    """
    task_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_FALLOUT_TASK,
        (
            task_id,
            plan_id,
            item_id,
            product_order_id,
            service_order_id,
            failure_reason,
            failure_code,
            attempts,
            json.dumps(payload),
        ),
    )
    return task_id


def load_fallout_task(conn: Executor, task_id: str) -> dict[str, Any] | None:
    """Load one fallout task by its id, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_FALLOUT_TASK_BY_ID, (task_id,)))
    if not rows:
        return None
    return _fallout_from_row(rows[0])


def resolve_fallout_task(
    conn: Executor,
    task_id: str,
    *,
    state: str,
    last_action: str | None,
    action_comment: str | None,
) -> None:
    """Resolve (or cancel) a fallout task after the operator action (the
    caller validated the action against the task's state and the item's
    PONR position)."""
    conn.execute(_RESOLVE_FALLOUT_TASK, (state, last_action, action_comment, task_id))


# --------------------------------------------------------------------------
# Revision work functions
# --------------------------------------------------------------------------


def insert_revision(
    conn: Executor,
    *,
    plan_id: str,
    generation: int,
    revision_ref: str,
    diff: dict[str, Any],
    outcome: str,
    rejection_report: dict[str, Any] | None,
) -> str:
    """Insert the auditable revision row; return its id.

    **Unique-ref aware:** ``(plan_id, revision_ref)`` is the revision-dedupe
    backstop — a duplicate ref raises ``psycopg.errors.UniqueViolation``
    (non-retryable; the primary guard is
    :func:`compare_and_set_revision_ref`, which the caller runs first).
    """
    revision_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_REVISION,
        (
            revision_id,
            plan_id,
            generation,
            revision_ref,
            json.dumps(diff),
            outcome,
            json.dumps(rejection_report) if rejection_report is not None else None,
        ),
    )
    return revision_id


def load_revisions_for_plan(conn: Executor, plan_id: str) -> list[dict[str, Any]]:
    """The plan's revision history, oldest first (the audit trail)."""
    return [
        _revision_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_REVISIONS_FOR_PLAN, (plan_id,)))
    ]


# --------------------------------------------------------------------------
# Order-status roll-up projection
# --------------------------------------------------------------------------


def upsert_order_status(
    conn: Executor,
    *,
    product_order_id: str,
    service_order_id: str,
    plan_id: str,
    state: str,
    jeopardy: bool,
    items_total: int,
    items_completed: int,
    items_running: int,
    items_pending: int,
    items_failed: int,
    last_signal: str | None = None,
    last_reported_at: datetime | None = None,
) -> None:
    """Upsert the roll-up projection row (``INSERT … ON CONFLICT
    (product_order_id) DO UPDATE``): the counters are derived from the item
    rows by the caller and overwritten, never accumulated (design › Data
    model — the OCC hot spot)."""
    conn.execute(
        _UPSERT_ORDER_STATUS,
        (
            product_order_id,
            service_order_id,
            plan_id,
            state,
            jeopardy,
            items_total,
            items_completed,
            items_running,
            items_pending,
            items_failed,
            last_signal,
            last_reported_at,
        ),
    )


def load_order_status(conn: Executor, product_order_id: str) -> dict[str, Any] | None:
    """The order's roll-up row, or None when no plan exists yet."""
    rows = _rows_of(
        conn.execute(_SELECT_ORDER_STATUS_BY_PRODUCT_ORDER, (product_order_id,))
    )
    if not rows:
        return None
    return _status_from_row(rows[0])
