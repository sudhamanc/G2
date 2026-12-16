-- 0030_projection_order_item_id_drop_not_null.sql — adoption-grain rows carry
-- no order-item reference.
ALTER TABLE inventory_projection ALTER COLUMN order_item_id DROP NOT NULL;
