-- 0001_product_order.sql — one row per product order (design §2, D3/D5).
-- ``state`` is a typed column (the collection filter) with a text + CHECK enum
-- (DSQL has no CREATE TYPE); ``external_id`` carries the cross-entry
-- natural-key guard (UNIQUE allows multiple NULLs — a keyless order never
-- collides); the full TMF resource payload is kept as opaque jsonb (never
-- filtered on). **No TTL, no expiry column anywhere** — the 12-month rule is
-- structural (D5): an order open for years stays valid by construction.
CREATE TABLE product_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id               text,
  state                     text NOT NULL DEFAULT 'acknowledged',
  category                  text,
  description               text,
  priority                  text,
  requested_start_date      timestamptz,
  requested_completion_date timestamptz,
  order_payload             jsonb NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_external_id UNIQUE (external_id),
  CONSTRAINT ck_product_order_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);