-- 0002 — async index on published_at (derived from OUTBOX_DDL; the hub sweeper reads it).
CREATE INDEX ASYNC service_catalog_outbox_published_at_idx ON service_catalog_outbox (published_at);
