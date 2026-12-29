-- 0126 — the project_order_item (site-service) four-date columns
-- (add-four-date-model, design › project-management DDL). Added nullable with
-- no NOT NULL or DEFAULT (DSQL): the four dates, SLA basis date and source,
-- derived status and the four PM forecast-override columns (the override
-- reason is untrusted free text, never logged or emitted). One DDL statement
-- per file.
ALTER TABLE project_order_item
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN computed_forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN derived_status text,
  ADD COLUMN forecast_override_date timestamptz,
  ADD COLUMN forecast_override_reason text,
  ADD COLUMN forecast_override_actor text,
  ADD COLUMN forecast_override_at timestamptz;
