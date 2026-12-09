-- 0003_product_order_item_relationship.sql — one row per item relationship
-- (design §2, D9). The same-order constraint is enforced in the domain layer
-- (both items must belong to ``order_id``); ``relationship_type`` is free text
-- bounded by the contract enum (validated at the boundary, not in SQL — the
-- published TMF622 enum is informative). Plain REFERENCES, no CASCADE.
CREATE TABLE product_order_item_relationship (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id          uuid NOT NULL REFERENCES product_order(id),
  item_id           uuid NOT NULL REFERENCES product_order_item(id),
  related_item_id   uuid NOT NULL REFERENCES product_order_item(id),
  relationship_type text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_item_rel
    UNIQUE (order_id, item_id, related_item_id, relationship_type),
  CONSTRAINT ck_product_order_item_rel_self CHECK (item_id <> related_item_id)
);