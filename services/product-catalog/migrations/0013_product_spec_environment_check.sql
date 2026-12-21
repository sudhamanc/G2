-- 0013 — enum + not-null CHECK, added NOT VALID (the only supported ADD-constraint
-- form under the DSQL subset); the async VALIDATE job follows in 0014.
ALTER TABLE product_specification
  ADD CONSTRAINT ck_product_spec_environment
  CHECK (environment IS NOT NULL AND environment IN ('dev', 'test', 'prod'))
  NOT VALID;
