-- 0027_idx_product_order_expected_completion_date.sql — the ASYNC index on
-- the new typed column (add-four-date-model, design › Data model; DSQL rule
-- 5: every filtered or sorted value is a typed column, jsonb is never
-- indexed).
CREATE INDEX ASYNC product_order_expected_completion_date_idx
ON product_order (expected_completion_date);
