-- 0006 — order-item reads (design §2).
CREATE INDEX ASYNC billing_instruction_order_item_idx
  ON billing_instruction (order_id, order_item_id);
