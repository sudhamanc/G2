-- 0032_validate_ck_inventory_projection_grain.sql — async validation of the
-- grain (delivered rows all carry the order grain; the constraint holds).
ALTER TABLE ASYNC inventory_projection VALIDATE CONSTRAINT ck_inventory_projection_grain;
