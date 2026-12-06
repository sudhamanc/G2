-- 0018 — async index idx_sc_rule_lifecycle (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_rule_lifecycle ON service_catalog_rule (lifecycle_status);
