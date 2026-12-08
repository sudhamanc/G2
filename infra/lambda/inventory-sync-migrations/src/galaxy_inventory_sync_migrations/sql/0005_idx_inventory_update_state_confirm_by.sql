-- 0005 — async index: the sweeper scan (state, confirm_by) (design §2/§7).
CREATE INDEX ASYNC inventory_update_state_confirm_by_idx
  ON inventory_update (state, confirm_by);
