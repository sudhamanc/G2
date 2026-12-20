-- 0029 — effective dates: typed timestamptz columns (the activation gate and the
-- expiry sweep filter/sort on them; DSQL rule 5).
ALTER TABLE service_catalog_spec ADD COLUMN valid_from timestamptz;
