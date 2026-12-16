-- 0023 — async validation of the widened hub_mapping.direction CHECK
-- (add-appointment-flowback, design › Data model › 1; D2). ALTER TABLE ASYNC
-- … VALIDATE CONSTRAINT validates the existing rows against the new enum as a
-- DSQL job (every existing direction is in the original enum — a subset — so
-- it succeeds). The constraint already applies to new writes (added NOT VALID
-- in 0022). One DDL statement per file.
ALTER TABLE ASYNC hub_mapping VALIDATE CONSTRAINT ck_hub_mapping_direction;