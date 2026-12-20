-- 0019 — version numbering becomes per (family, environment) (D2/ADR-0026 §1).
-- The new unique index is created FIRST (0020 then drops the delivered
-- constraint) so version-creation uniqueness is never unguarded; while every row
-- is 'dev' the two constraints are equivalent, so delivered behaviour is
-- bit-for-bit unchanged (HLD Risks).
CREATE UNIQUE INDEX ASYNC uq_product_spec_family_env_version
  ON product_specification (family_key, environment, version_number);
