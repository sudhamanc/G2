-- 0014 — async index idx_sc_pattern_lifecycle (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_pattern_lifecycle ON service_catalog_pattern (lifecycle_status);
