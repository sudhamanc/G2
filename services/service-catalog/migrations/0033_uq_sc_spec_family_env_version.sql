-- 0033 — version numbering becomes per (family, environment) (D2/ADR-0026 §1).
-- The new unique index is created FIRST (0034 then drops the delivered
-- constraint) so version-creation uniqueness is never unguarded; while every row
-- is 'dev' the two constraints are equivalent.
CREATE UNIQUE INDEX ASYNC uq_sc_spec_family_env_version
  ON service_catalog_spec (family_key, environment, version_number);
