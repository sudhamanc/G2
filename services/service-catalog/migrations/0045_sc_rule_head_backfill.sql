-- 0045 — backfill every live head row into environment 'dev' (DML-only file).
-- Preserves the guard state exactly — active_rule_id, row_version and updated_at
-- are carried over verbatim, so no active-rule pointer is lost (design › Data
-- model). Every existing row is 'dev'.
INSERT INTO service_catalog_rule_head_v2
  (product_spec_id, environment, active_rule_id, row_version, updated_at)
SELECT product_spec_id, 'dev', active_rule_id, row_version, updated_at
FROM service_catalog_rule_head;
