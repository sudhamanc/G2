-- 0005 — Versioned decomposition rules (ADR-0007 condition document).
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_spec_id    text NOT NULL,
  version_number     integer NOT NULL CHECK (version_number >= 1),
  lifecycle_status   text NOT NULL DEFAULT 'draft'
                       CHECK (lifecycle_status IN ('draft','active','retired')),
  condition_version  text NOT NULL DEFAULT '1' CHECK (condition_version IN ('1')),
  condition          jsonb NOT NULL DEFAULT '[]'::jsonb,
  row_version        integer NOT NULL DEFAULT 0,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_rule_psv_version UNIQUE (product_spec_id, version_number)
);
