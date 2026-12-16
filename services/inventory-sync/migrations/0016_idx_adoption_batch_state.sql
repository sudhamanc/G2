-- 0016_idx_adoption_batch_state.sql — the state-filtered batch collection.
CREATE INDEX ASYNC idx_adoption_batch_state ON adoption_batch (state);
