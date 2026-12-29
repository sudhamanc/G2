-- 0036 — the classification index on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2). Serves classification-filtered reads (e.g. umbrella lookup)
-- without the parent key. CREATE INDEX ASYNC per DSQL rule 6 (separate
-- file — one DDL statement per file).
CREATE INDEX ASYNC product_order_classification_idx
ON product_order (order_classification);
