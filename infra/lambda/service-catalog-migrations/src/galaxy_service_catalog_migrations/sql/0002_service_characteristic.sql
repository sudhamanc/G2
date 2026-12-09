-- 0002 — Typed characteristic definitions of a service specification version.
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_characteristic (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  spec_id        uuid NOT NULL,
  position       integer NOT NULL,
  name           text NOT NULL,
  value_type     text NOT NULL CHECK (value_type IN ('string','integer','decimal','boolean')),
  required       boolean NOT NULL DEFAULT false,
  min_value      numeric,
  max_value      numeric,
  allowed_values jsonb,
  CONSTRAINT uq_sc_char_spec_name UNIQUE (spec_id, name),
  CONSTRAINT ck_sc_char_range CHECK (min_value IS NULL OR max_value IS NULL OR min_value <= max_value)
);
