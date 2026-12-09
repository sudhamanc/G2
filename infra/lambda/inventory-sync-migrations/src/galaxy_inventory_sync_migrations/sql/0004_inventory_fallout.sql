-- 0004_inventory_fallout.sql — the ops queue of exhausted updates
-- (design §2). One fallout item per failed instruction; resolved (not
-- deleted) when an operator retry confirms. ``update_id`` is a logical
-- reference to inventory_update(id) — no FK.
CREATE TABLE inventory_fallout (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  update_id       uuid NOT NULL,
  order_id        text,
  order_item_id   text NOT NULL,
  system_id       text NOT NULL,
  reason          text NOT NULL,
  state           text NOT NULL DEFAULT 'open',
  created_at      timestamptz NOT NULL DEFAULT now(),
  resolved_at     timestamptz,
  CONSTRAINT ck_inventory_fallout_state CHECK (state IN ('open','resolved'))
);
