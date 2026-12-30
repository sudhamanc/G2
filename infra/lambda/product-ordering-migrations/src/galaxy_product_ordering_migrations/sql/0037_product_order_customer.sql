-- 0037_product_order_customer.sql — the customer-scoping projection
-- (scope-order-reads-to-assigned-customers task 2.1; ADR-0049; design › Data
-- model §1). One row per (order, customer reference) with composite primary
-- key (product_order_id, customer_key) and no ``id`` column; ``inherited``
-- records whether the row was copied from the supplemented order and
-- ``created_at`` is informational only (never filtered or indexed). The plain
-- FK to product_order has **no** ON DELETE CASCADE (component convention). No
-- TTL or expiry column (the 12-month rule is structural).
CREATE TABLE product_order_customer (
  product_order_id uuid NOT NULL REFERENCES product_order(id),
  customer_key     text NOT NULL,
  inherited        boolean NOT NULL DEFAULT false,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (product_order_id, customer_key)
);
