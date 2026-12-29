-- 0155 — async index on project_rollout_group (customer_project_id): serves the
-- groups-by-project list (add-project-hierarchy-model, amended design › Data
-- model, index project_rollout_group_project_idx). One statement per file (DSQL
-- rule 9).
CREATE INDEX ASYNC project_rollout_group_project_idx ON project_rollout_group (customer_project_id);
