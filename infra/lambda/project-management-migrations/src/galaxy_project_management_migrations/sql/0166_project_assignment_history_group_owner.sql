-- 0166 — project_assignment_history group owner columns (design › D1,
-- Migration Plan): the history row records the previous and new group owner
-- beside the person pair; owner_user_id becomes nullable so a group-mode
-- claim/assign/transfer/rule records no person owner. ALTER COLUMN … DROP NOT
-- NULL is DSQL-supported syntax; both new columns are plain nullable ADD
-- COLUMN (no DSQL-rejected NOT NULL/DEFAULT or inline constraint). One DDL
-- statement per file (DSQL rule 9).
ALTER TABLE project_assignment_history ADD COLUMN owner_group_id uuid, ADD COLUMN previous_owner_group_id uuid, ALTER COLUMN owner_user_id DROP NOT NULL;
