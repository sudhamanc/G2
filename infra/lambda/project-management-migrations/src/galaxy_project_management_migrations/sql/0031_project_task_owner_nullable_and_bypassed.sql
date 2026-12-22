-- 0031 (M03) — task owner nullable + status enum extension (design › Data
-- model › M03, D4). One ALTER, two actions: a task on an unassigned project
-- has no owner (owner → nullable); the status CHECK gains 'bypassed' (the
-- bypass terminal state). NOT VALID: the new enum is a superset of the
-- delivered values, so existing rows need no revalidation and the CHECK
-- applies immediately to new/updated rows. ``ALTER COLUMN … DROP NOT NULL``
-- is DSQL-supported syntax (DSQL user guide › ALTER TABLE,
-- alter-table-syntax-support.html — verified for the m-2589 deploy blocker;
-- unlike ADD COLUMN, it carries no NOT NULL/DEFAULT clause).
ALTER TABLE project_task
  ALTER COLUMN owner DROP NOT NULL,
  ADD CONSTRAINT ck_project_task_status
    CHECK (status IN ('open', 'inProgress', 'completed', 'bypassed')) NOT VALID;