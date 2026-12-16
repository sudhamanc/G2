-- 0023_item_installed_base_read_at.sql — when the validation read happened
-- (the entry's readAt stamp).
ALTER TABLE product_order_item ADD COLUMN installed_base_read_at timestamptz;
