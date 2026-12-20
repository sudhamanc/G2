-- 0022 — async index for the expiry sweep's selection
-- (lifecycle_status = 'active' AND valid_to <= now()); the sweep's keyset cursor
-- orders by id (design › Workflows A).
CREATE INDEX ASYNC idx_product_spec_expiry ON product_specification (lifecycle_status, valid_to);
