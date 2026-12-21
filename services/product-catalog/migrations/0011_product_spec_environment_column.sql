-- 0011 — environment column (add-catalog-effective-dates-and-promotion,
-- design › Data model › product-catalog). One DDL statement per file (DSQL
-- rule 9). DSQL does NOT support DEFAULT on ALTER TABLE ADD COLUMN, so the
-- column is added nullable and the idempotent backfill 0012 sets existing rows
-- to 'dev' (all rows are dev, ADR-0026 decision 1); the enum + not-null CHECK
-- lands in 0013/0014.
ALTER TABLE product_specification ADD COLUMN environment text;
