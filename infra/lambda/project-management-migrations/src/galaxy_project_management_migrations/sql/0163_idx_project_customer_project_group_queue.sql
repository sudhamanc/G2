-- 0163 — idx_project_customer_project_group_queue (design › D1, D5, Query
-- plan): the partial group-queue index on (owner_group_id, created_at) WHERE
-- owner_group_id IS NOT NULL — FIFO over a group's queue and the
-- deletion-guard / ownerGroupId filter exact seek. CREATE INDEX ASYNC: the
-- runner waits on the job. One DDL statement per file (DSQL rule 9).
CREATE INDEX ASYNC idx_project_customer_project_group_queue ON project_customer_project (owner_group_id, created_at) WHERE owner_group_id IS NOT NULL;
