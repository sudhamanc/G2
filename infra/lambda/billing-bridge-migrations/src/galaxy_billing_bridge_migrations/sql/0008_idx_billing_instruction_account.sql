-- 0008 — the collection's billingAccountId filter (design §2).
CREATE INDEX ASYNC billing_instruction_account_idx
  ON billing_instruction (billing_account_id);
