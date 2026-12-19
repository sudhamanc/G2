-- 0043 (M15) — assignment history by project (design › Data model › M15).
CREATE INDEX ASYNC idx_project_assignment_history_project
  ON project_assignment_history (customer_project_id);