-- 0012 — async index idx_sc_char_spec (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_char_spec ON service_catalog_characteristic (spec_id);
