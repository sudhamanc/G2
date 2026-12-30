-- 0038_idx_product_order_customer_customer_idx.sql — the only index on the
-- customer-scoping projection (scope-order-reads-to-assigned-customers
-- task 2.1; ADR-0049; design › Data model §1). Serves the membership
-- predicate ``customer_key = ANY(<bound list>)`` in product-ordering and
-- service-ordering. CREATE INDEX ASYNC per DSQL rule 6 (separate
-- file — one DDL statement per file); never DESC, never a jsonb column.
CREATE INDEX ASYNC product_order_customer_customer_idx
ON product_order_customer (customer_key);
