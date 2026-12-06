-- 0015 — async index idx_sc_pattern_created (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_pattern_created ON service_catalog_pattern (created_at, id);
