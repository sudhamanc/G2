-- 0151 — fk_project_site_rollout_group (add-project-hierarchy-model, amended
-- design › Data model, blocker D1): the rollout-group FK is added NOT VALID —
-- the constraint applies to new writes immediately while existing rows are
-- validated asynchronously by 0153 (FK-to-existing-table via ADD CONSTRAINT …
-- NOT VALID). One DDL statement per file (DSQL rule 9).
ALTER TABLE project_site
  ADD CONSTRAINT fk_project_site_rollout_group
  FOREIGN KEY (rollout_group_id) REFERENCES project_rollout_group(id) NOT VALID;
