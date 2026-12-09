-- 0001 — Service specification versions (family, lifecycle, pattern pointer, OCC row_version).
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_spec (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  family_key             text NOT NULL,
  family_name            text NOT NULL,
  version_number         integer NOT NULL CHECK (version_number >= 1),
  name                   text NOT NULL,
  description            text,
  service_role           text NOT NULL CHECK (service_role IN ('CFS','RFS')),
  lifecycle_status       text NOT NULL DEFAULT 'draft'
                           CHECK (lifecycle_status IN ('draft','test','active','retired')),
  fulfillment_pattern_id uuid,
  row_version            integer NOT NULL DEFAULT 0,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_spec_family_version UNIQUE (family_key, version_number)
);
