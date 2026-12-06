-- 0001 — the service-catalog outbox table, derived statement-for-statement from py-common's
-- OUTBOX_DDL with the table renamed outbox -> service_catalog_outbox (parity test).
CREATE TABLE IF NOT EXISTS service_catalog_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
