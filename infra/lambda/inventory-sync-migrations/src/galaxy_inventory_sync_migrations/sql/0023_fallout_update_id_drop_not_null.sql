-- 0023_fallout_update_id_drop_not_null.sql — an adoption-entry fallout item
-- carries no instruction reference (the origin CHECK pins exactly one).
ALTER TABLE inventory_fallout ALTER COLUMN update_id DROP NOT NULL;
