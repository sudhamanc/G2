-- 0063 — audit vocabulary extension (add-archetype-registry, design › Data
-- model): drop the inline entity_type check auto-named
-- service_catalog_audit_record_entity_type_check. Re-added NOT VALID by 0064
-- and validated asynchronously by 0065 (mirrors integration-hub 0013–0015).
-- One DDL statement per file.
ALTER TABLE service_catalog_audit_record DROP CONSTRAINT service_catalog_audit_record_entity_type_check;
