-- 0123 — the order snapshot columns for the four-date model
-- (add-four-date-model, design › project-management DDL; migration range
-- 0123–0152). Added nullable with no NOT NULL or DEFAULT (DSQL rejects both
-- on ADD COLUMN — m-2589): ``acceptance_date`` is the order creation date,
-- ``lead_time_days`` the lead-time snapshot resolved at project ensure,
-- ``expected_completion_date`` the committed date and ``product_dependencies``
-- the opaque order dependency edge snapshot (jsonb, never filtered or
-- indexed — DSQL rule 5). One DDL statement per file.
ALTER TABLE project_order
  ADD COLUMN acceptance_date timestamptz,
  ADD COLUMN lead_time_days integer,
  ADD COLUMN expected_completion_date timestamptz,
  ADD COLUMN product_dependencies jsonb;
