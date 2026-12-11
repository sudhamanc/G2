-- 0001_billing_instruction.sql — one row per billing instruction (design §2).
-- The lifecycle's single source of truth (ADR-0012 pattern).
-- ``idempotency_key`` UNIQUE NOT NULL is the cross-entry, cross-principal
-- guard (D3); ``system_id`` is the resolved billing-system registry entry id,
-- recorded at dispatch so fallout and audit name the target even if the
-- registry changes later; ``confirm_by`` is the single reconciliation deadline
-- the sweeper scans on (confirmation deadline on ``sent``, next dispatch retry
-- time on ``accepted`` — two documented meanings, one column);
-- **no TTL and no expiry column** — instructions are audit-relevant.
CREATE TABLE billing_instruction (
  id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key          text NOT NULL,
  kind                     text NOT NULL,
  state                    text NOT NULL DEFAULT 'accepted',
  order_id                 text NOT NULL,
  order_item_id            text NOT NULL,
  product_specification_id text,
  billing_account_id       text NOT NULL,
  charge_start_date        date,
  system_id                text,
  external_charge_ref      text,
  attempts                 integer NOT NULL DEFAULT 0,
  last_error               text,
  confirmation_id          text,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now(),
  sent_at                  timestamptz,
  confirmed_at             timestamptz,
  cancelled_at             timestamptz,
  confirm_by               timestamptz,
  CONSTRAINT uq_billing_instruction_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_billing_instruction_kind CHECK (kind IN ('charge-start','charge-stop')),
  CONSTRAINT ck_billing_instruction_state CHECK (state IN
    ('accepted','sent','confirmed','failed','cancelled'))
);
