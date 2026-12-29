-- 0060 — async index for variant load/wholesale replacement per archetype.
CREATE INDEX ASYNC idx_sc_variant_archetype ON service_catalog_archetype_variant (archetype_id);
