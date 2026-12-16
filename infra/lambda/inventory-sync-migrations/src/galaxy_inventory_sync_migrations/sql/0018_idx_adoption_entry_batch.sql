-- 0018_idx_adoption_entry_batch.sql — the batch's entry children.
CREATE INDEX ASYNC idx_adoption_entry_batch ON adoption_entry (batch_id);
