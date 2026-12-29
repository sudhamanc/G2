-- 0027 — the parent order id on product_order: the umbrella roll-up key
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). Plain ``ADD COLUMN`` (DSQL has no inline column
-- constraint on ADD COLUMN — the FK is added NOT VALID in 0030 and validated
-- asynchronously by 0032). Set only on child orders and child-order
-- revisions; the composite index (parent_order_id, order_classification) is
-- 0033.
ALTER TABLE product_order ADD COLUMN parent_order_id uuid;
