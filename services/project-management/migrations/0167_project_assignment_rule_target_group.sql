-- 0167 — project_assignment_rule target group column (design › D8, Migration
-- Plan): a rule targets exactly one of a person (target_user_id) or a user
-- group (target_group_id); target_group_id is a plain nullable ADD COLUMN and
-- target_user_id becomes nullable (ALTER COLUMN … DROP NOT NULL is
-- DSQL-supported). The exactly-one CHECK is added NOT VALID in 0168 and
-- validated asynchronously by 0169. One DDL statement per file (DSQL rule 9).
ALTER TABLE project_assignment_rule ADD COLUMN target_group_id uuid, ALTER COLUMN target_user_id DROP NOT NULL;
