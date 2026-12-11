-- 0002_service_order_item.sql — one row per decomposition result (design §2).
-- Typed columns for every filter/join field (DSQL rule 5: jsonb is not
-- indexable); the mapped characteristics are opaque jsonb (never filtered
-- on); the PONR *fact* storage (D9 — reported downstream, never decided
-- here). The item's identity is the server-assigned ``id`` uuid — service
-- order items have **no caller-supplied id**; ``product_order_item_id`` is
-- the caller-supplied source product order item id (the traceability link
-- the spec requires, and the revision-diff match key).
CREATE TABLE service_order_item (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id           uuid NOT NULL REFERENCES service_order(id),
  action                     text NOT NULL DEFAULT 'add',
  state                      text NOT NULL DEFAULT 'acknowledged',
  product_order_item_id      text NOT NULL,
  service_specification_id   text NOT NULL,
  service_role               text,
  site_id                    text,
  rule_version_id            text NOT NULL,
  rule_version_number        integer NOT NULL,
  last_applied_revision_id   text,
  past_ponr                  boolean NOT NULL DEFAULT false,
  ponr_details               jsonb,
  characteristics            jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_item_action
    CHECK (action IN ('add', 'modify', 'delete', 'noChange', 'other')),
  CONSTRAINT ck_service_order_item_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);