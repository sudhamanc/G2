-- 0049 (M21) — the acceptance archive: unique per project (design › Data
-- model › M21, D7 — the one-per-project invariant) and its lookup.
CREATE UNIQUE INDEX ASYNC uq_project_customer_acceptance_project
  ON project_customer_acceptance (customer_project_id);