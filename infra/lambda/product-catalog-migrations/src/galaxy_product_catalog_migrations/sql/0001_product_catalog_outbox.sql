-- 0001_product_catalog_outbox.sql — the product-catalog component's outbox
-- table (m-0027/D9 resolution, confirmed m-0052: component-prefixed outbox
-- tables). Derived statement-for-statement from py-common's OUTBOX_DDL (the
-- table renamed ``outbox`` → ``product_catalog_outbox``; a unit test proves
-- the parity). Applied by the product-catalog stack's migration custom
-- resource (the event-hub pattern: the custom resource bundles byte-identical
-- copies of these files). The hub sweeper reads it via the
-- ``GALAXY_OUTBOX_TABLES`` registry.
CREATE TABLE IF NOT EXISTS product_catalog_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
