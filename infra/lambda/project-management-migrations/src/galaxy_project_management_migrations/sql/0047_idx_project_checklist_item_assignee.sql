-- 0047 (M19) — the my-follow-ups checklist-item query (design › Data model ›
-- M19, D9): assignee + not complete.
CREATE INDEX ASYNC idx_project_checklist_item_assignee
  ON project_checklist_item (assigned_to_user_id, state);