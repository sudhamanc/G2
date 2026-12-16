-- 0013 — the point lookup by task (the freshness leg retires by task).
CREATE INDEX ASYNC idx_checkpoint_task ON deadline_sweep_checkpoint (task_id);