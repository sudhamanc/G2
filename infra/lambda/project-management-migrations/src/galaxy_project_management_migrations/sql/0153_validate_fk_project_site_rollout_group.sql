-- 0153 — async validation of fk_project_site_rollout_group
-- (add-project-hierarchy-model, amended design › Data model, blocker D1).
-- ALTER TABLE ASYNC … VALIDATE CONSTRAINT validates the existing rows as a DSQL
-- job; existing rows carry NULL rollout_group_id (column added nullable in
-- 0149), so validation succeeds. The FK already applies to new writes (added
-- NOT VALID in 0151). One DDL statement per file (DSQL rule 9).
ALTER TABLE ASYNC project_site VALIDATE CONSTRAINT fk_project_site_rollout_group;
