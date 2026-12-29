-- 0035 — the orchestration_plan_item four-date columns (add-four-date-model,
-- design › orchestration DDL). Added nullable with no NOT NULL or DEFAULT
-- (DSQL rejects both on ADD COLUMN): ``product_order_item_id`` maps the
-- product order item; the four dates (requested, committed, forecast,
-- actual); SLA basis date and source; the at-risk and overdue flags; derived
-- status; the four jeopardy source flags (step timer, slippage, hold,
-- fallout) and ``jeopardy_reason`` (the effective ``jeopardy`` flag stays the
-- OR of the sources — ADR-0043). ``due_date`` is retained as the
-- requested-date alias. One DDL statement per file.
ALTER TABLE orchestration_plan_item
  ADD COLUMN product_order_item_id text,
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN at_risk boolean,
  ADD COLUMN overdue boolean,
  ADD COLUMN derived_status text,
  ADD COLUMN step_timer_jeopardy boolean,
  ADD COLUMN slippage_jeopardy boolean,
  ADD COLUMN hold_jeopardy boolean,
  ADD COLUMN fallout_jeopardy boolean,
  ADD COLUMN jeopardy_reason text;
