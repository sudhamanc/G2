-- 0037 — environment column on service_catalog_rule (rules carry environment
-- ONLY — no effective dates; rules inherit effective behavior through promotion,
-- design › Data model). One DDL statement per file (DSQL rule 9).
ALTER TABLE service_catalog_rule ADD COLUMN environment text DEFAULT 'dev';
