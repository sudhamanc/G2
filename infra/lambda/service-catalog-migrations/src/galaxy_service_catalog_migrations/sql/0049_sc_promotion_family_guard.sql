-- 0049 — write-skew serializer for family-scoped operations (one row per
-- family; the delivered rule_head guard-row technique, D9). Every same-family
-- write transaction (promotion create, apply, rollback) upserts this row.
CREATE TABLE service_catalog_promotion_family_guard (
  family_key text PRIMARY KEY,
  row_version integer NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now()
);
