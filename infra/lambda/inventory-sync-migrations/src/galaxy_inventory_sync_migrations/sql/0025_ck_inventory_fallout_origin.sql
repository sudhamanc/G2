-- 0025_ck_inventory_fallout_origin.sql — the origin grain: every fallout item
-- names EITHER an instruction OR an adoption entry (added NOT VALID + async
-- validate — the DSQL-documented pattern).
ALTER TABLE inventory_fallout ADD CONSTRAINT ck_inventory_fallout_origin
  CHECK (update_id IS NOT NULL OR adoption_entry_id IS NOT NULL) NOT VALID;
