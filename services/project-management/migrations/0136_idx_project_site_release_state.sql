-- 0136 — async index on project_site (release_state): serves the site-list
-- releaseState filter (add-project-hierarchy-model, amended design › Data
-- model, index project_site_release_state_idx). One statement per file (DSQL
-- rule 9).
CREATE INDEX ASYNC project_site_release_state_idx ON project_site (release_state);
