-- 0047 — the orchestration_plan_item.resolved_completion_mode CHECK (add-capability-registry).
-- Added NOT VALID: it applies to new writes immediately, and 0048 validates
-- existing rows asynchronously (NULL legacy rows pass). DSQL rejects a CHECK
-- inside ADD COLUMN (0025). One DDL statement per file.
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_resolved_completion_mode
  CHECK (resolved_completion_mode IN ('sync','callback','poll')) NOT VALID;
