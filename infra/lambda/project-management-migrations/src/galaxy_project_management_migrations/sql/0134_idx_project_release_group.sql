-- 0134 — async index on project_release (rollout_group_id): serves the
-- releases-by-group list (add-project-hierarchy-model, amended design › Data
-- model, index project_release_group_idx). One statement per file (DSQL rule 9).
CREATE INDEX ASYNC project_release_group_idx ON project_release (rollout_group_id);
