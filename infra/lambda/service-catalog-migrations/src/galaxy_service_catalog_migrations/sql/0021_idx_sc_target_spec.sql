-- 0021 — async index idx_sc_target_spec (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_target_spec ON service_catalog_rule_target (spec_id);
