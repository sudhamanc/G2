-- 0045 — the orchestration_plan_item.adapter_kind CHECK (add-capability-registry).
-- Added NOT VALID: it applies to new writes immediately, and 0046 validates
-- existing rows asynchronously (NULL legacy rows pass). DSQL rejects a CHECK
-- inside ADD COLUMN (0025). One DDL statement per file.
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_adapter_kind
  CHECK (adapter_kind IN ('automated','manual')) NOT VALID;
