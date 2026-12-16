-- 0011_deadline_sweep_checkpoint.sql — the once-per-due-date guarantee
-- (ADR-0027). Checkpoints are EXEMPT from age-based retention (TM-3):
-- retired solely by the closed-task freshness leg.
CREATE TABLE deadline_sweep_checkpoint (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  task_id      text NOT NULL,
  category     text NOT NULL,
  due_date     date NOT NULL,
  notified_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_checkpoint_category CHECK (category IN ('task-due','overdue'))
);