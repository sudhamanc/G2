-- 0019 — hub_outbox: the delivered outbox schema, component-prefixed
-- (add-appointment-flowback, design › Data model › 1; D3 — the hub becomes an
-- event producer). Derived statement-for-statement from py-common's
-- OUTBOX_DDL with the table renamed outbox -> hub_outbox (the
-- project_outbox / service_catalog_outbox precedent; parity-tested), so the
-- event-hub sweeper's eligibility query covers it with zero code change —
-- only the GALAXY_OUTBOX_TABLES config addition. aggregate_id = the event
-- subject = the external reference. One DDL statement per file.
CREATE TABLE IF NOT EXISTS hub_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);