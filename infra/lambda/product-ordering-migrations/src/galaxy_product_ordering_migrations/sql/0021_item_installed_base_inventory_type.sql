-- 0021_item_installed_base_inventory_type.sql — the entry's inventory type
-- (product | service | resource) as validated at intake.
ALTER TABLE product_order_item ADD COLUMN installed_base_inventory_type text;
