-- 0027 — the orchestration_plan_item.sla_basis_source CHECK
-- (add-four-date-model, design › orchestration DDL: two-value vocabulary
-- ``committed`` | ``leadTimeFallback``). Added NOT VALID: the constraint
-- applies to new writes immediately and existing rows are validated
-- asynchronously by 0028 (NULL legacy rows pass the CHECK — NULL is UNKNOWN).
-- One DDL statement per file.
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_sla_basis_source
  CHECK (sla_basis_source IN ('committed','leadTimeFallback')) NOT VALID;
