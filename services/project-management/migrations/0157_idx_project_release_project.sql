-- 0157 — async index on project_release (customer_project_id): serves the
-- releases-by-project read (add-project-hierarchy-model, amended design › Data
-- model, index project_release_project_idx). One statement per file (DSQL rule
-- 9).
CREATE INDEX ASYNC project_release_project_idx ON project_release (customer_project_id);
