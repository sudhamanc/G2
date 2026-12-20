-- 0012 — backfill (DML-only file; idempotent — a no-op when ADD COLUMN already
-- backfilled via DEFAULT). Every existing row is 'dev' (ADR-0026 decision 1).
UPDATE product_specification SET environment = 'dev' WHERE environment IS NULL;
