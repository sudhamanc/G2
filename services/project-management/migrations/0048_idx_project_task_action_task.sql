-- 0048 (M20) — the task-action log by task (design › Data model › M20).
CREATE INDEX ASYNC idx_project_task_action_task ON project_task_action (project_task_id);