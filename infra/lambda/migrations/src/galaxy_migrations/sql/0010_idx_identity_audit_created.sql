-- 0010 — async index on identity_audit_entry (created_at: the audit trail
-- is read newest first). No `DESC` on the index key: DSQL rejects sort
-- order on index keys (FeatureNotSupported; m-0756 precedent, notifications
-- fix 524cf43b). The query still serves `ORDER BY created_at DESC` via a
-- backward scan of the index. One DDL statement per file.
CREATE INDEX ASYNC idx_identity_audit_created ON identity_audit_entry (created_at);
