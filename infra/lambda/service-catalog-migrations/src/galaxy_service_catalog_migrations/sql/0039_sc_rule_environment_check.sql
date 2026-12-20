-- 0039 — enum + not-null CHECK, added NOT VALID; VALIDATE in 0040.
ALTER TABLE service_catalog_rule
  ADD CONSTRAINT ck_sc_rule_environment NOT VALID
  CHECK (environment IS NOT NULL AND environment IN ('dev', 'test', 'prod'));
