-- 0136 — the project_site four-date and roll-up columns (add-four-date-model,
-- design › project-management DDL). Added nullable with no NOT NULL or
-- DEFAULT (DSQL): the four site-level dates, SLA basis date and source, the
-- site lead time (longest-path sum over its products) and derived status.
-- One DDL statement per file.
ALTER TABLE project_site
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN computed_forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN site_lead_time_days integer,
  ADD COLUMN derived_status text;
