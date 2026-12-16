-- 0033_idx_inventory_projection_adoption_entry.sql — the adoption-entry
-- projection lookup.
CREATE INDEX ASYNC idx_inventory_projection_adoption_entry
  ON inventory_projection (adoption_entry_id);
