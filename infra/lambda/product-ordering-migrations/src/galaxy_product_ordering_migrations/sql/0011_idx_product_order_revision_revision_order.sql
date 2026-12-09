-- 0011 — async index for the reverse lookup (the revision's own read;
-- design §2).
CREATE INDEX ASYNC product_order_revision_revision_order_idx
  ON product_order_revision (revision_order_id);
