-- 0046 (M18) — gate counts and item listing by checklist (design › Data
-- model › M18).
CREATE INDEX ASYNC idx_project_checklist_item_checklist
  ON project_checklist_item (project_checklist_id);