-- 0031 (M03) — task owner nullable + status enum extension (design › Data
-- model › M03, D4). One ALTER, two actions: a task on an unassigned project
-- has no owner (owner → nullable); the status CHECK gains 'bypassed' (the
-- bypass terminal state). NOT VALID: the new enum is a superset of the
-- delivered values, so existing rows need no revalidation and the CHECK
-- applies immediately to new/updated rows.
ALTER TABLE project_task
  ALTER COLUMN owner DROP NOT NULL,
  ADD CONSTRAINT ck_project_task_status
    CHECK (status IN ('open', 'inProgress', 'completed', 'bypassed')) NOT VALID;