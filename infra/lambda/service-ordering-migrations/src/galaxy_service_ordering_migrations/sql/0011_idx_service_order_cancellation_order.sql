-- 0011 — async index on the active-cancellation check (design §2; the cancel
-- command re-reads the service order's cancellations inside the transaction).
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_cancellation_order_idx
  ON service_order_cancellation (service_order_id);
