-- 0026_validate_ck_inventory_fallout_origin.sql — async validation of the
-- origin grain (delivered rows all carry update_id; the constraint holds).
ALTER TABLE ASYNC inventory_fallout VALIDATE CONSTRAINT ck_inventory_fallout_origin;
