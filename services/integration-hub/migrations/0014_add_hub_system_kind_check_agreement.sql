-- 0014 — re-add the hub_system.kind CHECK with ``agreement`` (design ›
-- Configuration; task 5.2; ADR-0018 §5). DSQL requires CHECK constraints
-- added via ALTER TABLE to use NOT VALID (the constraint applies to new
-- writes immediately; existing rows are validated asynchronously by 0015).
-- Every existing row's kind is in the original enum — a subset of this one —
-- so the async validation (0015) always succeeds. One DDL statement per file.
ALTER TABLE hub_system
  ADD CONSTRAINT ck_hub_system_kind
  CHECK (kind IN ('fulfillment','billing','inventory','party','cpq','agreement')) NOT VALID;