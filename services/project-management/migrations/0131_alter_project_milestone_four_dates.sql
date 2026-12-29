-- 0131 — the project_milestone four-date columns (add-four-date-model,
-- design › project-management DDL: the same column set as 0126). Added
-- nullable with no NOT NULL or DEFAULT (DSQL): the four dates, SLA basis date
-- and source, derived status and the four PM forecast-override columns. The
-- milestone keeps ``due_date`` as the requested date and ``achieved_at`` as
-- the actual date. One DDL statement per file.
ALTER TABLE project_milestone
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
