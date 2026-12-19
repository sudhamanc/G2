-- 0028 — async index for the audit collection's entity filter + newest-first sort.
CREATE INDEX ASYNC idx_product_audit_entity
  ON product_catalog_audit_record (entity_type, entity_id, recorded_at);
