-- 0015_create_adoption_entry.sql — one row per submitted adoption entry
-- (design › Data model). The lifecycle mirrors the instruction lifecycle:
-- ``pending → dispatched → adopted | failed``, with ``rejected`` terminal from
-- ``pending`` (invalid input, never dispatched). The per-entry idempotency key
-- ``<batchId>#e<index>`` is UNIQUE and stable across resubmission, sweeper
-- re-dispatch and operator retry, so the source of truth applies each entry
-- exactly once. ``confirm_by`` is the single reconciliation deadline the
-- sweeper scans on; ``confirmation_id`` gives confirmation idempotency. Every
-- filter/sort field is a typed column; ``payload`` is the sole opaque jsonb.
CREATE TABLE adoption_entry (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  batch_id           uuid NOT NULL REFERENCES adoption_batch(id),
  entry_index        integer NOT NULL,
  idempotency_key    text NOT NULL,
  inventory_type     text NOT NULL,
  customer_id        text NOT NULL,
  site_id            text,
  inventory_item_id  text,
  payload            jsonb NOT NULL,
  state              text NOT NULL DEFAULT 'pending',
  attempts           integer NOT NULL DEFAULT 0,
  assigned_system_id text,
  external_ref       text,
  last_error         text,
  confirmation_id    text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  dispatched_at      timestamptz,
  confirmed_at       timestamptz,
  confirm_by         timestamptz,
  CONSTRAINT uq_adoption_entry_batch_index UNIQUE (batch_id, entry_index),
  CONSTRAINT uq_adoption_entry_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_adoption_entry_type CHECK (inventory_type IN
    ('product','service','resource')),
  CONSTRAINT ck_adoption_entry_state CHECK (state IN
    ('pending','dispatched','adopted','rejected','failed'))
);
