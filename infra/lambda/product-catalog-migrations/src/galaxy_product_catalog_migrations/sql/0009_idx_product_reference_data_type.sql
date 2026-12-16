-- 0009 — Async index for the collection's `type` filter (design › Data model;
-- DSQL rule 6: CREATE INDEX ASYNC; attributes jsonb is never indexed).
CREATE INDEX ASYNC idx_product_reference_data_type ON product_catalog_reference_data (type);