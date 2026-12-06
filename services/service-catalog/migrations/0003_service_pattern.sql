-- 0003 — Versioned fulfillment patterns (canonical DSL document + content hash).
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_pattern (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  spec_id            uuid NOT NULL,
  version_number     integer NOT NULL CHECK (version_number >= 1),
  name               text,
  description        text,
  lifecycle_status   text NOT NULL DEFAULT 'draft'
                       CHECK (lifecycle_status IN ('draft','test','published','retired')),
  dsl_version        text NOT NULL CHECK (dsl_version IN ('1.0')),
  step_count         integer NOT NULL,
  content            jsonb NOT NULL,
  content_sha256     text NOT NULL CHECK (char_length(content_sha256) = 64),
  row_version        integer NOT NULL DEFAULT 0,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_pattern_spec_version UNIQUE (spec_id, version_number)
);
