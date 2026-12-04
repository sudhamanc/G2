-- 0010 — async index on identity_audit_entry (created_at DESC: the audit
-- trail is read newest first). One DDL statement per file.
CREATE INDEX ASYNC idx_identity_audit_created ON identity_audit_entry (created_at DESC);