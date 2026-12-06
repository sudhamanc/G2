-- 0019 — async index idx_sc_rule_created (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_rule_created ON service_catalog_rule (created_at, id);
