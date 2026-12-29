-- 0059 — async index for the pattern-retirement + reservation guards by base
-- pattern reference.
CREATE INDEX ASYNC idx_sc_archetype_pattern ON service_catalog_archetype (pattern_id);
