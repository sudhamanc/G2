-- 0003_billing_fallout.sql — the ops queue of exhausted instructions
-- (design §2). One fallout item per ``failed`` instruction; **resolved**
-- (not deleted) when an operator retry confirms (same transaction as the
-- billing-state update).
CREATE TABLE billing_fallout (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  instruction_id  uuid NOT NULL,
  order_id        text NOT NULL,
  order_item_id   text NOT NULL,
  system_id       text NOT NULL,
  reason          text NOT NULL,
  state           text NOT NULL DEFAULT 'open',
  created_at      timestamptz NOT NULL DEFAULT now(),
  resolved_at     timestamptz,
  CONSTRAINT ck_billing_fallout_state CHECK (state IN ('open','resolved'))
);
