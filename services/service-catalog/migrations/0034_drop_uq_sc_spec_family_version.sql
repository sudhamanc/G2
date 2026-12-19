-- 0034 — drop the delivered UNIQUE(family_key, version_number) constraint now
-- that the widened (family_key, environment, version_number) unique index exists.
ALTER TABLE service_catalog_spec DROP CONSTRAINT uq_sc_spec_family_version;
