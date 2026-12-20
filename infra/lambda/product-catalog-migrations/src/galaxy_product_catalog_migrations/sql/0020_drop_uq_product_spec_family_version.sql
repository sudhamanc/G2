-- 0020 — drop the delivered UNIQUE(family_key, version_number) constraint now
-- that the widened (family_key, environment, version_number) unique index exists
-- (DSQL: DROP CONSTRAINT drops the underlying index).
ALTER TABLE product_specification DROP CONSTRAINT uq_product_spec_family_version;
