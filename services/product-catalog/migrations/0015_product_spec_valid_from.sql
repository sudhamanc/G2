-- 0015 — effective dates: typed timestamptz columns (the activation gate and the
-- expiry sweep filter/sort on them; DSQL rule 5 — every filtered field typed).
ALTER TABLE product_specification ADD COLUMN valid_from timestamptz;
