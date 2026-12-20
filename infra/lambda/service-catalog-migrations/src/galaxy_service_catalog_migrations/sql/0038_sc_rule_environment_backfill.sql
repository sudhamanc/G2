-- 0038 — backfill (DML-only file; idempotent). Every existing row is 'dev'.
UPDATE service_catalog_rule SET environment = 'dev' WHERE environment IS NULL;
