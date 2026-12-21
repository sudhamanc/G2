-- 0040 (M12) — the unassigned queue (design › Data model › M12): the partial
-- index on the claim pool (owner-less rows) with the FIFO sort (created_at).
-- The WHERE partial-index form is verified on the local DSQL setup like the
-- other ALTERs (the delivered partial unique index 0009 proves DSQL supports
-- partial indexes). Requires 0029/M01 (the owner_user_id column) — the runner
-- applies files in version order.
CREATE INDEX ASYNC idx_project_customer_project_unassigned
  ON project_customer_project (created_at) WHERE owner_user_id IS NULL;