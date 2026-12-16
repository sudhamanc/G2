-- 0022_item_installed_base_source_system.sql — the registry entry id that
-- served the validation read (the entry's sourceSystem stamp).
ALTER TABLE product_order_item ADD COLUMN installed_base_source_system text;
