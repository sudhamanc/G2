-- 0011 — environment column (add-catalog-effective-dates-and-promotion,
-- design › Data model › product-catalog). One DDL statement per file (DSQL
-- rule 9). DSQL cannot SET NOT NULL, so the column is added nullable with a
-- DEFAULT that backfills every existing row ('dev' — all rows are dev, ADR-0026
-- decision 1); the enum + not-null CHECK lands in 0013/0014.
ALTER TABLE product_specification ADD COLUMN environment text DEFAULT 'dev';
