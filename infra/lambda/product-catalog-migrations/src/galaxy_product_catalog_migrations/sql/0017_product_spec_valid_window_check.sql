-- 0017 — window consistency backstop (the app rejects validTo <= validFrom with a
-- 400 first; the CHECK is the database-level guard). Added NOT VALID; VALIDATE in 0018.
ALTER TABLE product_specification
  ADD CONSTRAINT ck_product_spec_valid_window
  CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_to > valid_from)
  NOT VALID;
