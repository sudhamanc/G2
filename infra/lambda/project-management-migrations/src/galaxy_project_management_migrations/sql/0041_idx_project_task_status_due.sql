-- 0041 (M13) — the overdue derivation (design › Data model › M13, D8): the
-- status filter + due-date range. Overdue = due_date < now() AND status not
-- in {completed, bypassed} (the spec's cancelled term is carried as a reserved
-- exclusion — no task-cancel state exists in this change).
CREATE INDEX ASYNC idx_project_task_status_due ON project_task (status, due_date);