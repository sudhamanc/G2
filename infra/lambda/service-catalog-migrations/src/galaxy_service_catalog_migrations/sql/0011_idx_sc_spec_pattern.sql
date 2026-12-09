-- 0011 — async index idx_sc_spec_pattern (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_spec_pattern ON service_catalog_spec (fulfillment_pattern_id);
