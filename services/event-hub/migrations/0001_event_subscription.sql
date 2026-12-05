-- 0001_event_subscription.sql — TMF688 hub registrations (design §Data model).
-- One DDL statement per file (DSQL rule 9). UUID PK via gen_random_uuid();
-- the state enum is text + CHECK (no CREATE TYPE on DSQL); every filtered or
-- sorted field (state, consumer_id, created_at) is a typed column; query_json
-- is opaque and NEVER filtered or indexed (the raw query text drives rule
-- provisioning; the parsed form is for Studio introspection only).
CREATE TABLE event_subscription (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  callback        text NOT NULL,
  consumer_id     text NOT NULL,
  query           text NOT NULL DEFAULT '',
  query_json      jsonb NOT NULL DEFAULT '{}'::jsonb,
  state           text NOT NULL DEFAULT 'active'
                  CHECK (state IN ('active', 'retired')),
  queue_name      text,
  dlq_name        text,
  rule_name       text,
  queue_hub_owned boolean NOT NULL DEFAULT true,
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  retired_at      timestamptz
);