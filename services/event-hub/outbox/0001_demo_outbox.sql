-- 0001_demo_outbox.sql — the demo component's outbox table (D9:
-- component-prefixed outbox tables). Derived from py-common's OUTBOX_DDL
-- (the table renamed ``outbox`` → ``demo_outbox``; a unit test proves the
-- parity statement-for-statement). Applied by the event-hub stack's
-- demo_outbox migration custom resource (the identity-stack pattern: the
-- custom resource bundles byte-identical copies of these files).
CREATE TABLE IF NOT EXISTS demo_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);