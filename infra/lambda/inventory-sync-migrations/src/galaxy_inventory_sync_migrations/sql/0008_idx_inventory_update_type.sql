-- 0008 — async index: the collection's inventoryType filter (design §2).
CREATE INDEX ASYNC inventory_update_type_idx
  ON inventory_update (inventory_type);
