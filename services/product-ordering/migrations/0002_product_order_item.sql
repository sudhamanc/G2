-- 0002_product_order_item.sql — one row per order item (design §2). Typed
-- columns for the spec reference (validation + usage registration); the item
-- payload is opaque jsonb. ``item_key`` is the caller-supplied item ``id``,
-- unique within the order — the handle item relationships and the spec's
-- "naming the offending item" errors use. ``product_specification_id`` is
-- **text, not a foreign key**: it references another component's resource
-- (the catalog's version id), validated over REST at acceptance (D4) — no
-- cross-component schema coupling. Plain REFERENCES without ON DELETE CASCADE.
CREATE TABLE product_order_item (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                      uuid NOT NULL REFERENCES product_order(id),
  item_key                      text NOT NULL,
  action                        text NOT NULL,
  quantity                      integer,
  product_specification_id      text NOT NULL,
  product_specification_version text,
  item_payload                  jsonb NOT NULL,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_item_key UNIQUE (order_id, item_key),
  CONSTRAINT ck_product_order_item_action
    CHECK (action IN ('add', 'modify', 'delete', 'noChange'))
);