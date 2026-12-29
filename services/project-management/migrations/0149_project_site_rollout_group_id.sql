-- 0149 — project_site.rollout_group_id (add-project-hierarchy-model, amended
-- design › Data model, blocker D1; ADR-0046): plain ADD COLUMN, nullable — a
-- site is in no group or one group (at-most-one group and the unreleased-only
-- removal rule are enforced in the domain transaction, because removal sets it
-- back to NULL). DSQL rejects inline column constraints on ADD COLUMN
-- (SQLSTATE 0A000), so the group FK is added NOT VALID in 0151 and validated
-- asynchronously in 0153. One DDL statement per file (DSQL rule 9).
ALTER TABLE project_site ADD COLUMN rollout_group_id uuid;
