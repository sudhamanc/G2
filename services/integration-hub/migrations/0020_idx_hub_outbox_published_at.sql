-- 0020 — async index on hub_outbox.published_at (derived from OUTBOX_DDL;
-- the event-hub sweeper reads it — add-appointment-flowback, design › Data
-- model › 1). One DDL statement per file.
CREATE INDEX ASYNC hub_outbox_published_at_idx ON hub_outbox (published_at);