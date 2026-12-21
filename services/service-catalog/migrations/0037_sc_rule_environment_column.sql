-- 0037 — environment column on service_catalog_rule (rules carry environment
-- ONLY — no effective dates; rules inherit effective behavior through promotion,
-- design › Data model). One DDL statement per file (DSQL rule 9). DSQL does NOT
-- support DEFAULT on ALTER TABLE ADD COLUMN, so the column is added nullable and
-- the idempotent backfill 0038 sets existing rows to 'dev'.
ALTER TABLE service_catalog_rule ADD COLUMN environment text;
