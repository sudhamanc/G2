-- 0044 — rule-head re-key as a COPY-SWAP (ADR-0026 decision 6; HLD question 8).
-- DSQL cannot ADD PRIMARY KEY, so the re-key on the live guard table is a
-- copy-swap: this replacement table carries the widened key
-- (product_spec_id, environment). One DDL statement per file (DSQL rule 9).
CREATE TABLE service_catalog_rule_head_v2 (
  product_spec_id text NOT NULL,
  environment     text NOT NULL DEFAULT 'dev'
                    CHECK (environment IN ('dev', 'test', 'prod')),
  active_rule_id  uuid,
  row_version     integer NOT NULL DEFAULT 0,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (product_spec_id, environment)
);
