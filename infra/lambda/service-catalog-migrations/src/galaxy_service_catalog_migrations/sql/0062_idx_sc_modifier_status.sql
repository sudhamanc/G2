-- 0062 — async index for the active modifier listing / status filter.
CREATE INDEX ASYNC idx_sc_modifier_status ON service_catalog_modifier (status);
