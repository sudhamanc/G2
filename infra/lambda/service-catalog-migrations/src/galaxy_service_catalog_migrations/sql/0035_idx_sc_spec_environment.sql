-- 0035 — async index on the collection's environment filter (design › Data model).
CREATE INDEX ASYNC idx_sc_spec_environment ON service_catalog_spec (environment);
