-- 0011 — async index: the projection's inventoryType filter (design §2).
CREATE INDEX ASYNC inventory_projection_type_idx
  ON inventory_projection (inventory_type);
