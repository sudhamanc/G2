-- 0017_idx_adoption_batch_created_at.sql — newest-first batch ordering.
CREATE INDEX ASYNC idx_adoption_batch_created_at ON adoption_batch (created_at);
