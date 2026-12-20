-- 0054 — async index for the audit collection's actor filter + newest-first sort.
CREATE INDEX ASYNC idx_sc_audit_actor
  ON service_catalog_audit_record (actor_id, recorded_at);
