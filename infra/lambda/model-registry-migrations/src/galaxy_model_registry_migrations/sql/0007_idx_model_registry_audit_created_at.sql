-- 0007 — async index on the audit created_at (the newest-first list — design §2).
CREATE INDEX ASYNC model_registry_audit_created_at_idx ON model_registry_audit (created_at);
