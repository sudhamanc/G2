-- 0043 — the orchestration_plan_item.derived_status index
-- (add-four-date-model, design › orchestration DDL): serves derived-status
-- filters on a typed column (never jsonb). One DDL statement per file.
CREATE INDEX ASYNC orchestration_plan_item_derived_status_idx
ON orchestration_plan_item (derived_status);
