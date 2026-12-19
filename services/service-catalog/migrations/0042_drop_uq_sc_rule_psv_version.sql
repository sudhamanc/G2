-- 0042 — drop the delivered UNIQUE(product_spec_id, version_number) constraint
-- now that the widened (product_spec_id, environment, version_number) unique
-- index exists.
ALTER TABLE service_catalog_rule DROP CONSTRAINT uq_sc_rule_psv_version;
