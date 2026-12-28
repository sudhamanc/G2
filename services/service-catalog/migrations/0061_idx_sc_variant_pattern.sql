-- 0061 — async index for the pattern-retirement + reservation guards by
-- variant pattern reference.
CREATE INDEX ASYNC idx_sc_variant_pattern ON service_catalog_archetype_variant (pattern_id);
