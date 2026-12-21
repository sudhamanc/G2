-- 0031 — window consistency backstop (the app rejects validTo <= validFrom with a
-- 400 first). Added NOT VALID; VALIDATE in 0032.
ALTER TABLE service_catalog_spec
  ADD CONSTRAINT ck_sc_spec_valid_window
  CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_to > valid_from)
  NOT VALID;
