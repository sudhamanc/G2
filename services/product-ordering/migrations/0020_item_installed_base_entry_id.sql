-- 0020_item_installed_base_entry_id.sql — the validated installed-base
-- reference on a lifecycle order item (add-installed-base-read-and-adopt
-- design › Data model). Text, not a foreign key — the entry lives in another
-- component's source of truth (the product_specification_id precedent). No
-- index: retrieval is always via the order item.
ALTER TABLE product_order_item ADD COLUMN installed_base_entry_id text;
