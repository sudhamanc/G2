-- 0023 — Async index for the collection's `type` filter (design › Data model;
-- DSQL rule 6: CREATE INDEX ASYNC; attributes jsonb is never indexed).
CREATE INDEX ASYNC idx_sc_reference_data_type ON service_catalog_reference_data (type);