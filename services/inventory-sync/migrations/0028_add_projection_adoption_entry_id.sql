-- 0028_add_projection_adoption_entry_id.sql — the adoption entry the
-- projection row records (logical reference — no FK).
ALTER TABLE inventory_projection ADD COLUMN adoption_entry_id uuid;
