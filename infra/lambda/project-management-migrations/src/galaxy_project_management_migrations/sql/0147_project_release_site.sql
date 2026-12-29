-- 0147 — project_release_site: release membership — a site is in at most one
-- release (UNIQUE (site_id)) and the composite primary key dedupes membership
-- (add-project-hierarchy-model, design › Data model; ADR-0046). The site's
-- releaseId is derived by joining this table, never stored. One DDL statement
-- per file (DSQL rule 9).
CREATE TABLE project_release_site (
  release_id uuid NOT NULL REFERENCES project_release(id),
  site_id    uuid NOT NULL REFERENCES project_site(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (release_id, site_id),
  CONSTRAINT uq_project_release_site_site UNIQUE (site_id)
);
