-- 0020 — async index idx_sc_target_rule (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_target_rule ON service_catalog_rule_target (rule_id);
