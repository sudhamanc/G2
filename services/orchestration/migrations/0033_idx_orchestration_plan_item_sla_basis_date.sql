-- 0033 — the orchestration_plan_item.sla_basis_date index
-- (add-four-date-model, design › orchestration DDL): serves the sweeper's
-- basis-date scan and overdue/at-risk evaluation on a typed column. One DDL
-- statement per file.
CREATE INDEX ASYNC orchestration_plan_item_sla_basis_date_idx
ON orchestration_plan_item (sla_basis_date);
