-- 0005 — the order-item projection (design §2, D4). One row per order item:
-- ``state`` mirrors the order state (updated in the same transaction as the
-- order state change); ``jeopardy`` / ``jeopardy_reason`` come from the
-- jeopardy signal (D5).
CREATE TABLE project_order_item (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_project_id uuid NOT NULL REFERENCES project_order(id),
  order_item_id    text NOT NULL,
  state            text NOT NULL,
  jeopardy         boolean NOT NULL DEFAULT false,
  jeopardy_reason  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_order_item UNIQUE (order_project_id, order_item_id)
);
