-- 0001_inventory_update.sql — one row per inventory-update instruction
-- (design §2). The lifecycle's single source of truth (ADR-0010).
-- ``idempotency_key`` UNIQUE NOT NULL is the cross-entry, cross-principal
-- guard (D3); ``confirm_by`` is the single reconciliation deadline the
-- sweeper scans on (§3.3); **no TTL and no expiry column** — instructions
-- are audit-relevant (T-16).
CREATE TABLE inventory_update (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key     text NOT NULL,
  inventory_type      text NOT NULL,
  action              text NOT NULL,
  order_id            text NOT NULL,
  order_item_id       text NOT NULL,
  site_id             text,
  inventory_item_id   text,
  payload             jsonb NOT NULL,
  state               text NOT NULL DEFAULT 'accepted',
  attempts            integer NOT NULL DEFAULT 0,
  assigned_system_id  text NOT NULL,
  external_ref        text,
  last_error          text,
  confirmation_id     text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  sent_at             timestamptz,
  confirmed_at        timestamptz,
  cancelled_at        timestamptz,
  confirm_by          timestamptz,
  CONSTRAINT uq_inventory_update_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_inventory_update_type CHECK (inventory_type IN ('product','service','resource')),
  CONSTRAINT ck_inventory_update_action CHECK (action IN ('activate','terminate')),
  CONSTRAINT ck_inventory_update_state CHECK (state IN
    ('accepted','sent','confirmed','failed','cancelled'))
);
