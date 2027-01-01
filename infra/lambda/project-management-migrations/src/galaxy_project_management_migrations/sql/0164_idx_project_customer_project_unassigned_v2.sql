-- 0164 — idx_project_customer_project_unassigned_v2 (design › D1, D5, Query
-- plan): the shared unassigned-queue partial index re-keyed to the two-column
-- predicate WHERE owner_user_id IS NULL AND owner_group_id IS NULL on
-- (created_at) for the FIFO sort. CREATE INDEX ASYNC: the runner waits on the
-- job. One DDL statement per file (DSQL rule 9).
CREATE INDEX ASYNC idx_project_customer_project_unassigned_v2 ON project_customer_project (created_at) WHERE owner_user_id IS NULL AND owner_group_id IS NULL;
