-- 0031_ck_inventory_projection_grain.sql — exactly one grain per row: the
-- order-driven grain OR the adoption grain (added NOT VALID + async validate;
-- the delivered order-driven UNIQUE stays for order rows — NULLs are distinct
-- in unique indexes, so it is vacuous for adoption rows; at-most-once for an
-- adoption projection write is guaranteed by the entry-state guard).
ALTER TABLE inventory_projection ADD CONSTRAINT ck_inventory_projection_grain
  CHECK ((order_id IS NOT NULL AND order_item_id IS NOT NULL)
     OR (adoption_batch_id IS NOT NULL AND adoption_entry_id IS NOT NULL))
  NOT VALID;
