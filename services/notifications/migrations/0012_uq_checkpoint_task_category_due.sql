-- 0012 — the once-per-due-date guarantee: unique (task_id, category,
-- due_date). A due-date change is a NEW key and re-opens notification with
-- no invalidation logic.
CREATE UNIQUE INDEX ASYNC uq_checkpoint_task_category_due
  ON deadline_sweep_checkpoint (task_id, category, due_date);