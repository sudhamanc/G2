-- 0010 — the billing-state collection's billingAccountId filter (design §2).
CREATE INDEX ASYNC billing_state_account_idx ON billing_state (billing_account_id);
