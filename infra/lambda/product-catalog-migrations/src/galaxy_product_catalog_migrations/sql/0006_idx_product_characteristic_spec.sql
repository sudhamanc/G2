-- 0006 — async index on the characteristic child load (design §2; the unique
-- constraint's index may already cover specification_id — kept explicit for
-- query-plan clarity at showcase scale). DSQL rule 6: CREATE INDEX ASYNC.
CREATE INDEX ASYNC idx_product_characteristic_spec ON product_characteristic (specification_id);
