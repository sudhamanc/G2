-- 0002_inventory_projection.sql — the local read model of confirmed state
-- (design §2). Grain: order item x inventory type x site. The site sentinel
-- is '' (NOT NULL keeps the unique grain total); ``in_flight_update_id`` is
-- a logical reference to inventory_update(id) — no FK (written and cleared
-- in the same transaction as the instruction; an FK would only add a
-- lock-ordering hazard).
CREATE TABLE inventory_projection (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id             text NOT NULL,
  order_item_id        text NOT NULL,
  site_id              text NOT NULL DEFAULT '',
  inventory_type       text NOT NULL,
  state                text NOT NULL DEFAULT 'pending',
  last_confirmed_at    timestamptz,
  in_flight_update_id  uuid,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_inventory_projection_grain
    UNIQUE (order_id, order_item_id, site_id, inventory_type),
  CONSTRAINT ck_inventory_projection_type CHECK (inventory_type IN ('product','service','resource')),
  CONSTRAINT ck_inventory_projection_state CHECK (state IN ('pending','active','terminated'))
);
