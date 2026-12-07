-- 0012 — async index on the revision→service-order reverse lookup (design
-- §2; the contract's ``DecompositionRun.revisionReport`` assembly reads it).
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_revision_revision_order_idx
  ON service_order_revision (revision_order_id);
