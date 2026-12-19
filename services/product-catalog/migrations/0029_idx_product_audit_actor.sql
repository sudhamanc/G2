-- 0029 — async index for the audit collection's actor filter + newest-first sort.
CREATE INDEX ASYNC idx_product_audit_actor
  ON product_catalog_audit_record (actor_id, recorded_at);
