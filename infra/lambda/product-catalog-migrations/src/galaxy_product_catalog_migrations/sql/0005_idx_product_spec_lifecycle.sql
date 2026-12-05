-- 0005 — async index on the collection's lifecycle_status filter (design §2;
-- DSQL rule 6: CREATE INDEX ASYNC, one statement per file).
CREATE INDEX ASYNC idx_product_spec_lifecycle ON product_specification (lifecycle_status);
