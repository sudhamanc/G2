-- 0030 — effective dates (upper bound; nullable = unbounded).
ALTER TABLE service_catalog_spec ADD COLUMN valid_to timestamptz;
