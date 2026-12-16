-- 0029_projection_order_id_drop_not_null.sql — adoption-grain rows carry no
-- order reference (the grain CHECK pins exactly one grain per row).
ALTER TABLE inventory_projection ALTER COLUMN order_id DROP NOT NULL;
