-- 0012 — async index: the fallout state filter (design §2).
CREATE INDEX ASYNC inventory_fallout_state_idx ON inventory_fallout (state);
