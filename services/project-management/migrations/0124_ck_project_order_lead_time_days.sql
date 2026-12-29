-- 0124 — the project_order.lead_time_days bounds CHECK (add-four-date-model,
-- design › project-management DDL: bounds 1..365, NULL allowed for legacy
-- rows). Added NOT VALID: the constraint applies to new writes immediately
-- and existing rows are validated asynchronously by 0125 (NULL rows pass the
-- CHECK — NULL is UNKNOWN). One DDL statement per file.
ALTER TABLE project_order
  ADD CONSTRAINT ck_project_order_lead_time_days
  CHECK (lead_time_days IS NULL OR (lead_time_days >= 1 AND lead_time_days <= 365)) NOT VALID;
