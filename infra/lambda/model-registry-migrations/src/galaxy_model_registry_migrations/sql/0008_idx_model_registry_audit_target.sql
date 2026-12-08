-- 0008 — async index on the audit target filters (design §2).
CREATE INDEX ASYNC model_registry_audit_target_idx ON model_registry_audit (target_type, target_id);
