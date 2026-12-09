-- 0002 — async index on the outbox published_at filter (derived from
-- py-common's OUTBOX_DDL; the sweeper's eligibility query reads it).
CREATE INDEX ASYNC demo_outbox_published_at_idx ON demo_outbox (published_at);