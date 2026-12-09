-- 0011 — the billing-state collection's state filter (design §2).
CREATE INDEX ASYNC billing_state_state_idx ON billing_state (state);
