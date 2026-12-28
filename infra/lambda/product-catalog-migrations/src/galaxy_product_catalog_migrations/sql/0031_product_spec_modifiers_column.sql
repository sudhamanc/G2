-- 0031 — product specification modifier declaration (add-archetype-registry,
-- design › Data model › product-catalog migrations). One DDL statement per
-- file (DSQL rule 9). ``modifiers`` is jsonb, evaluated in app and never
-- indexed (DSQL rule 5); added nullable with no DEFAULT (DSQL does not
-- support DEFAULT on ALTER TABLE ADD COLUMN).
ALTER TABLE product_specification ADD COLUMN modifiers jsonb;
