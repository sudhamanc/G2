-- 0150 — ck_project_site_release_state (add-project-hierarchy-model, amended
-- design › Data model, blocker D1): the release lifecycle enum CHECK —
-- unreleased | released, text + CHECK (no CREATE TYPE, DSQL rule 7) — added
-- NOT VALID (the 0116/0117 precedent): the constraint applies to new writes
-- immediately while existing rows are validated asynchronously by 0152. One DDL
-- statement per file (DSQL rule 9).
ALTER TABLE project_site
  ADD CONSTRAINT ck_project_site_release_state
  CHECK (release_state IN ('unreleased', 'released')) NOT VALID;
