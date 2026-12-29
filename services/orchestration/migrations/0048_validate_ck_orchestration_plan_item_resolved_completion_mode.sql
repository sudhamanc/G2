-- 0048 — async validation of the orchestration_plan_item.resolved_completion_mode
-- CHECK (0047). NULL legacy rows pass. One DDL statement per file.
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_resolved_completion_mode;
