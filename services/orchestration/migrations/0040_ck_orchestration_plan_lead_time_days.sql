-- 0040 — the orchestration_plan.lead_time_days bounds CHECK
-- (add-four-date-model, design › orchestration DDL / ADR-0039: bounds 1..365,
-- NULL allowed for legacy rows). Added NOT VALID: the constraint applies to
-- new writes immediately and existing rows are validated asynchronously by
-- 0041 (NULL rows pass the CHECK — NULL is UNKNOWN). One DDL statement per
-- file.
ALTER TABLE orchestration_plan
  ADD CONSTRAINT ck_orchestration_plan_lead_time_days
  CHECK (lead_time_days IS NULL OR (lead_time_days >= 1 AND lead_time_days <= 365)) NOT VALID;
