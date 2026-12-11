-- 0010 — the PM row-filter index (typed customer_external_id column, DSQL
-- rule 5; ``WHERE customer_external_id = ANY(%s)``).
CREATE INDEX ASYNC project_customer_project_customer_idx
  ON project_customer_project (customer_external_id);
