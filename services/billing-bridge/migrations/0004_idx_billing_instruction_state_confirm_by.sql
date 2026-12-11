-- 0004 — the sweeper's bounded-page scan (design §2/§7):
-- ``state IN ('accepted','sent') AND confirm_by <= now() ORDER BY confirm_by``.
CREATE INDEX ASYNC billing_instruction_state_confirm_by_idx
  ON billing_instruction (state, confirm_by);
