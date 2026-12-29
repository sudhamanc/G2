-- 0038 — the orchestration_plan_item.derived_status CHECK
-- (add-four-date-model, design › orchestration DDL / ADR-0040: the five-value
-- vocabulary complete, notApplicable, overdue, atRisk, onTrack). Added NOT
-- VALID; existing rows are validated asynchronously by 0039 (NULL legacy rows
-- pass the CHECK). One DDL statement per file.
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_derived_status
  CHECK (derived_status IN ('complete','notApplicable','overdue','atRisk','onTrack')) NOT VALID;
