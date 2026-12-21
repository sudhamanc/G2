-- 0025 — environment column on service_catalog_spec (add-catalog-effective-dates-
-- and-promotion, design › Data model › service-catalog). One DDL statement per
-- file (DSQL rule 9). DSQL does NOT support DEFAULT on ALTER TABLE ADD COLUMN,
-- so the column is added nullable and the idempotent backfill 0026 sets existing
-- rows to 'dev' (all rows are dev, ADR-0026 decision 1); the enum + not-null
-- CHECK lands in 0027/0028.
ALTER TABLE service_catalog_spec ADD COLUMN environment text;
