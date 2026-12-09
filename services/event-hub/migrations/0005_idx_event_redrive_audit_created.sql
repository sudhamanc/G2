-- 0005 — async index on the redrive audit time order (design §Data model).
CREATE INDEX ASYNC idx_event_redrive_audit_created ON event_redrive_audit (created_at);