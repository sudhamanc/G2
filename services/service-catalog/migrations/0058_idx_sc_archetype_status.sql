-- 0058 — async index for the archetype collection's status filter.
CREATE INDEX ASYNC idx_sc_archetype_status ON service_catalog_archetype (status);
