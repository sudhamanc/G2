-- 0002 — async index on the outbox published_at filter (derived from
-- py-common's OUTBOX_DDL; the hub sweeper's eligibility query reads it).
CREATE INDEX ASYNC billing_bridge_outbox_published_at_idx ON billing_bridge_outbox (published_at);
