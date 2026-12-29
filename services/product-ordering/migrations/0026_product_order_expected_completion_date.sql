-- 0026_product_order_expected_completion_date.sql — the committed (FOC)
-- completion date set by order operations through PATCH /productOrder/{id}
-- (add-four-date-model, design › Data model / D4; req: product-ordering ›
-- The product order carries a settable expected completion date). One
-- nullable timestamptz column, no NOT NULL and no DEFAULT (DSQL rejects both
-- on ALTER TABLE ADD COLUMN — the backfill is lazy, Migration Plan step 3).
ALTER TABLE product_order ADD COLUMN expected_completion_date timestamptz;
