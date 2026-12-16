-- 0022 — re-add the hub_mapping.direction CHECK with ``notification``
-- (add-appointment-flowback, design › Data model › 1; D2). DSQL requires CHECK
-- constraints added via ALTER TABLE to use NOT VALID (the constraint applies
-- to new writes immediately; existing rows are validated asynchronously by
-- 0023). Every existing row's direction is in the original enum — a subset of
-- this one — so the async validation (0023) always succeeds. One DDL statement
-- per file.
ALTER TABLE hub_mapping
  ADD CONSTRAINT ck_hub_mapping_direction
  CHECK (direction IN ('request','response','notification')) NOT VALID;