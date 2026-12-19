-- 0041 — rule version numbering becomes per (product_spec_id, environment)
-- (D2/ADR-0026 §1). The new unique index is created FIRST (0042 then drops the
-- delivered constraint).
CREATE UNIQUE INDEX ASYNC uq_sc_rule_psv_env_version
  ON service_catalog_rule (product_spec_id, environment, version_number);
