-- 0025 — the orchestration_plan snapshot columns for the four-date model
-- (add-four-date-model, design › orchestration DDL; migration range
-- 0025–0054). Added nullable with no NOT NULL or DEFAULT (DSQL rejects both
-- on ADD COLUMN): ``acceptance_date`` is the product order's creationDate,
-- ``lead_time_days`` the lead-time snapshot resolved at plan build, and
-- ``product_dependencies`` the opaque order dependency edge snapshot (jsonb,
-- never filtered or indexed — DSQL rule 5). One DDL statement per file.
ALTER TABLE orchestration_plan
  ADD COLUMN acceptance_date timestamptz,
  ADD COLUMN lead_time_days integer,
  ADD COLUMN product_dependencies jsonb;
