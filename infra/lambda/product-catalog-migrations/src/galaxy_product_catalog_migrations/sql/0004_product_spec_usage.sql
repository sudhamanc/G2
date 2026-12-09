-- 0004_product_spec_usage.sql — the order-reference registry (design §2 / D6,
-- the change-4 seam). NO writer exists in this change — product-ordering
-- (change 4) registers order references here; the delete guard reads it now.
-- The unique constraint's leading column (specification_id) serves the delete
-- guard's lookup — no extra index. Plain REFERENCES without ON DELETE CASCADE
-- (a DB-level backstop: a TOCTOU race with change 4's future writer surfaces
-- as a contained 500, never a deletion of a referenced version).
CREATE TABLE product_spec_usage (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id   uuid NOT NULL REFERENCES product_specification(id),
  consumer_component text NOT NULL,
  external_ref       text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_spec_usage
    UNIQUE (specification_id, consumer_component, external_ref)
);
