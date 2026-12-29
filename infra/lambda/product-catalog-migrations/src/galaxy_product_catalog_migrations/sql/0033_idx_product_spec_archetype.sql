-- 0033 — async index on the product specification archetype collection filter
-- (add-archetype-registry, design › Data model › product-catalog migrations).
-- One DDL statement per file (DSQL rule 9); jsonb ``modifiers`` are never
-- indexed (DSQL rule 5).
CREATE INDEX ASYNC idx_product_spec_archetype ON product_specification (archetype_code);
