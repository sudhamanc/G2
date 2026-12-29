-- 0046 — async validation of the orchestration_plan_item.adapter_kind
-- CHECK (0045). NULL legacy rows pass. One DDL statement per file.
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_adapter_kind;
