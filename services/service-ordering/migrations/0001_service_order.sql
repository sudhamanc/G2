-- 0001_service_order.sql — one row per service order (design §2, D7/D8).
-- ``state`` is a typed column (the collection filter) with a text + CHECK enum
-- (DSQL has no CREATE TYPE); ``product_order_id`` is the cross-component key
-- the collection filters on and the decomposition idempotency guard
-- references — **not** unique here (TMF641 permits multiple service orders
-- per product order; the one-per-order limit of the walking skeleton is
-- enforced by the ``decomposition_run`` unique key, D5/D7). The full TMF
-- resource payload is kept as opaque jsonb (never filtered on). **No TTL, no
-- expiry column anywhere** — the 12-month rule is structural (D8): an order
-- open for years stays valid by construction.
CREATE TABLE service_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_order_id          text NOT NULL,
  state                     text NOT NULL DEFAULT 'acknowledged',
  category                  text,
  description               text,
  priority                  text,
  requested_start_date      timestamptz,
  requested_completion_date timestamptz,
  order_payload             jsonb NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);