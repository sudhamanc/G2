-- 0065 — asynchronously validate the re-added audit entity_type CHECK
-- (add-archetype-registry, design › Data model). ALTER TABLE ASYNC …
-- VALIDATE CONSTRAINT validates existing rows without blocking writes.
ALTER TABLE ASYNC service_catalog_audit_record VALIDATE CONSTRAINT ck_sc_audit_entity_type;
