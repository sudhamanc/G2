-- 0005 — the collection's orderId filter (design §2).
CREATE INDEX ASYNC billing_instruction_order_idx
  ON billing_instruction (order_id);
