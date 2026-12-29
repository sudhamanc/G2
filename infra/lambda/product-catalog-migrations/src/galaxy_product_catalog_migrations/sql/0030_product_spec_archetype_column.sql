-- 0030 — product specification archetype code (add-archetype-registry,
-- design › Data model › product-catalog migrations). One DDL statement per
-- file (DSQL rule 9). Added nullable with no DEFAULT (DSQL does not support
-- DEFAULT on ALTER TABLE ADD COLUMN); the seed backfill lands in 0032. No
-- NOT NULL / VALIDATE follows — pre-change non-seed rows stay declaration-less
-- (VS-ADV-1 residual).
ALTER TABLE product_specification ADD COLUMN archetype_code text;
