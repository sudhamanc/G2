-- 0007 — async index on the service-link child load (design §2). DSQL rule 6:
-- CREATE INDEX ASYNC, one statement per file.
CREATE INDEX ASYNC idx_product_service_link_spec ON product_service_link (specification_id);
