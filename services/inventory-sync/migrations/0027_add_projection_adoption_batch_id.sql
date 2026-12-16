-- 0027_add_projection_adoption_batch_id.sql — a confirmed adoption writes a
-- projection row carrying the adoption-batch reference instead of the order
-- references (design D13, additive). Logical reference — no FK.
ALTER TABLE inventory_projection ADD COLUMN adoption_batch_id uuid;
