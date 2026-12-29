-- 0159 — async index on project_site (rollout_group_id): serves the site-list
-- rolloutGroupId filter and group membership reads (add-project-hierarchy-model,
-- amended design › Data model, index project_site_rollout_group_idx). One
-- statement per file (DSQL rule 9).
CREATE INDEX ASYNC project_site_rollout_group_idx ON project_site (rollout_group_id);
