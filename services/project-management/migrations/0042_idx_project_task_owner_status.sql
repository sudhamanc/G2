-- 0042 (M14) — the my-follow-ups task query (design › Data model › M14, D9):
-- owner + open/inProgress.
CREATE INDEX ASYNC idx_project_task_owner_status ON project_task (owner, status);