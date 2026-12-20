-- 0036 — async index for the expiry sweep's selection
-- (lifecycle_status = 'active' AND valid_to <= now()).
CREATE INDEX ASYNC idx_sc_spec_expiry ON service_catalog_spec (lifecycle_status, valid_to);
