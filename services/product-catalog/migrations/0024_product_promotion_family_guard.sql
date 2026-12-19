-- 0024 — write-skew serializer for family-scoped operations (one row per
-- family; the delivered rule_head guard-row technique, D9). Every same-family
-- write transaction (promotion create, apply, rollback) upserts this row, so
-- concurrent violators collide (40001) and the whole transaction retries and
-- re-validates (design › Data model › OCC hot spots).
CREATE TABLE product_promotion_family_guard (
  family_key text PRIMARY KEY,
  row_version integer NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now()
);
