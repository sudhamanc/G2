-- 0027 — enum + not-null CHECK, added NOT VALID (the only supported ADD-constraint
-- form); the async VALIDATE job follows in 0028.
ALTER TABLE service_catalog_spec
  ADD CONSTRAINT ck_sc_spec_environment
  CHECK (environment IS NOT NULL AND environment IN ('dev', 'test', 'prod'))
  NOT VALID;
