-- 0006 — Typed rule targets so 'who references this spec' is an indexed query.
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_rule_target (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  rule_id            uuid NOT NULL,
  position           integer NOT NULL,
  spec_id            uuid NOT NULL,
  service_role       text NOT NULL CHECK (service_role IN ('CFS','RFS')),
  multiplicity       text NOT NULL CHECK (multiplicity IN ('perItem','perSite')),
  mappings           jsonb NOT NULL DEFAULT '[]'::jsonb,
  product_link_check text NOT NULL CHECK (product_link_check IN ('linked','notLinked')),
  CONSTRAINT uq_sc_target_rule_spec UNIQUE (rule_id, spec_id),
  CONSTRAINT uq_sc_target_rule_pos  UNIQUE (rule_id, position)
);
