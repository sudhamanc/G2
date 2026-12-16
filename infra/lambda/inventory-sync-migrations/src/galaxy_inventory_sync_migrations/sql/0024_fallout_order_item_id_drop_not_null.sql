-- 0024_fallout_order_item_id_drop_not_null.sql — an adoption-entry fallout
-- item names the entry, not an order item.
ALTER TABLE inventory_fallout ALTER COLUMN order_item_id DROP NOT NULL;
