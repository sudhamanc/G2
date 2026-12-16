-- 0018 — the outbox sweeper's published_at index (OUTBOX_DDL statement 2,
-- table renamed).
CREATE INDEX ASYNC notification_outbox_published_at_idx ON notification_outbox (published_at);