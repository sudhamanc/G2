-- 0021 — async index on the collection's environment filter (design › Data model).
CREATE INDEX ASYNC idx_product_spec_environment ON product_specification (environment);
