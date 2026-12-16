-- 0021_add_fallout_adoption_entry_id.sql — a fallout item names EITHER an
-- instruction OR an adoption entry (design › Data model, additive). Logical
-- reference to adoption_entry(id) — no FK (the delivered update_id pattern).
ALTER TABLE inventory_fallout ADD COLUMN adoption_entry_id uuid;
