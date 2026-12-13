-- 0015 — async validation of the widened hub_system.kind CHECK (design ›
-- Configuration; task 5.2; ADR-0018 §5). ALTER TABLE ASYNC … VALIDATE
-- CONSTRAINT validates the existing rows against the new enum as a DSQL job
-- (every existing kind is in the original enum — a subset — so it succeeds).
-- The constraint already applies to new writes (added NOT VALID in 0014).
-- One DDL statement per file.
ALTER TABLE ASYNC hub_system VALIDATE CONSTRAINT ck_hub_system_kind;