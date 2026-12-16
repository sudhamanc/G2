-- 0019_idx_adoption_entry_due.sql — the sweeper's due-entry scan
-- (state IN pending/dispatched AND confirm_by < now()).
CREATE INDEX ASYNC idx_adoption_entry_due ON adoption_entry (state, confirm_by);
