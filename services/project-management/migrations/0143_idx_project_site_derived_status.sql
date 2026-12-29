-- 0143 — the project_site.derived_status index (add-four-date-model,
-- design › project-management DDL): serves derived-status filters and
-- roll-ups over the site rows. One DDL statement per file.
CREATE INDEX ASYNC project_site_derived_status_idx
ON project_site (derived_status);
