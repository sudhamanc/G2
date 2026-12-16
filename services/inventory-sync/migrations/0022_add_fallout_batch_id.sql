-- 0022_add_fallout_batch_id.sql — the adoption batch the failed entry belongs
-- to (the fallout item names entry + batch + system + reason).
ALTER TABLE inventory_fallout ADD COLUMN batch_id text;
