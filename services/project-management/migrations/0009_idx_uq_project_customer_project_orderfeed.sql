-- 0009 — D2: one active event-fed project per customer (partial unique
-- index, DSQL ≥ 2026-10). The find-or-create's lost race (23505) propagates
-- to the transaction boundary → rollback → bounded retry re-reads the
-- committed winner (design §2 OCC table).
CREATE UNIQUE INDEX ASYNC uq_project_customer_project_orderfeed
  ON project_customer_project (customer_external_id)
  WHERE source = 'orderFeed' AND state = 'active';
