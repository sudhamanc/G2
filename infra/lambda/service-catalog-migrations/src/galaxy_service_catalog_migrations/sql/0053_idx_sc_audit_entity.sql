-- 0053 — async index for the audit collection's entity filter + newest-first sort.
CREATE INDEX ASYNC idx_sc_audit_entity
  ON service_catalog_audit_record (entity_type, entity_id, recorded_at);
