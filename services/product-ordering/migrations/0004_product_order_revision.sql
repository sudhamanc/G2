-- 0004_product_order_revision.sql — the original↔revision link (design §2,
-- D8). The unique constraint's leading column (original_order_id) serves the
-- original→revisions lookup; the async index on revision_order_id (0011)
-- serves the reverse (the revision's own read). Plain REFERENCES, no CASCADE.
CREATE TABLE product_order_revision (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  original_order_id  uuid NOT NULL REFERENCES product_order(id),
  revision_order_id  uuid NOT NULL REFERENCES product_order(id),
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_revision
    UNIQUE (original_order_id, revision_order_id)
);