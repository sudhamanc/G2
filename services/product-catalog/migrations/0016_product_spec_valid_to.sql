-- 0016 — effective dates (upper bound; nullable = unbounded).
ALTER TABLE product_specification ADD COLUMN valid_to timestamptz;
