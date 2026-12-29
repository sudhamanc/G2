-- 0148 — project_site.release_state (add-project-hierarchy-model, amended
-- design › Data model, blocker D1; ADR-0046): plain ADD COLUMN, nullable — DSQL
-- rejects NOT NULL/DEFAULT and ANY inline column constraint on ADD COLUMN
-- (SQLSTATE 0A000), so the release lifecycle enum is added in three separate
-- one-statement migrations: this plain column (0148), the CHECK added NOT
-- VALID (0150) and its async validation (0152). The separate re-runnable DML
-- backfill (0154) sets pre-existing sites released. One DDL statement per file
-- (DSQL rule 9).
ALTER TABLE project_site ADD COLUMN release_state text;
