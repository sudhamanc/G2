-- 0026 — backfill (DML-only file; idempotent). Every existing row is 'dev'.
UPDATE service_catalog_spec SET environment = 'dev' WHERE environment IS NULL;
