-- 0008 — async index idx_sc_spec_lifecycle (design › Data model, CREATE INDEX ASYNC, one per file).
CREATE INDEX ASYNC idx_sc_spec_lifecycle ON service_catalog_spec (lifecycle_status);
