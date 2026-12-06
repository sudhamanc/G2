-- 0017 — async index idx_sc_rule_psv (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_rule_psv ON service_catalog_rule (product_spec_id);
