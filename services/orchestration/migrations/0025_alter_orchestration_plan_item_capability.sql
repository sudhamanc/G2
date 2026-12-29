-- 0025_alter_orchestration_plan_item_capability.sql — the plan item's pinned
-- capability routing and completion data (add-capability-registry, design ›
-- Detailed design §3.3; ADR-0038). One ALTER TABLE adding ten **nullable**
-- columns with no back-fill: pre-existing rows read NULL and keep the
-- delivered fixed-system behavior. ``capability_name``/``adapter_kind``/
-- ``adapter_id``/``routing_rule_id``/``resolved_system_id``/
-- ``resolved_operation``/``resolved_completion_mode``/``resolved_at`` are the
-- pinned routing written only by the plan-item insert path (plan build and
-- amendment-add) and never recomputed; ``manual_task_id`` is the job read's
-- pointer written only by the ``create-manual-task`` transition; both enum
-- columns are text + CHECK (DSQL has no CREATE TYPE). ``completion_data`` is
-- jsonb (never indexed, filtered or sorted) and is written only by the
-- completion command's guarded UPDATE — it exists only on this table.
ALTER TABLE orchestration_plan_item
  ADD COLUMN capability_name text,
  ADD COLUMN adapter_kind text CHECK (adapter_kind IN ('automated','manual')),
  ADD COLUMN adapter_id uuid,
  ADD COLUMN routing_rule_id uuid,
  ADD COLUMN resolved_system_id text,
  ADD COLUMN resolved_operation text,
  ADD COLUMN resolved_completion_mode text
    CHECK (resolved_completion_mode IN ('sync','callback','poll')),
  ADD COLUMN resolved_at timestamptz,
  ADD COLUMN manual_task_id uuid,
  ADD COLUMN completion_data jsonb;
