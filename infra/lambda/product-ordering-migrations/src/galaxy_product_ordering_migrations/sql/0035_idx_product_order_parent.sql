-- 0035 — the composite parent + classification index on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2). Serves the umbrella roll-up's counting-child load
-- ``WHERE parent_order_id = ? AND order_classification = 'child'``: the
-- roll-up key leads, the classification is the second key. CREATE INDEX
-- ASYNC per DSQL rule 6 (separate file — one DDL statement per file).
CREATE INDEX ASYNC product_order_parent_idx
ON product_order (parent_order_id, order_classification);
