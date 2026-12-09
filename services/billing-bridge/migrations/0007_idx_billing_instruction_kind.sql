-- 0007 — the collection's kind filter (design §2).
CREATE INDEX ASYNC billing_instruction_kind_idx
  ON billing_instruction (kind);
