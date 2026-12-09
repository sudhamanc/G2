-- 0007 — GUARD ROW (design D9a/G1): one per product spec version that has ever had an activation.
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_rule_head (
  product_spec_id text PRIMARY KEY,
  active_rule_id  uuid,
  row_version     integer NOT NULL DEFAULT 0,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
