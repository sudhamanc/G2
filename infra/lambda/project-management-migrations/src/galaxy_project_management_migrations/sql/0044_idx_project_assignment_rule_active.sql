-- 0044 (M16) — rule evaluation (design › Data model › M16): active rules in
-- priority order (the first-match-wins read).
CREATE INDEX ASYNC idx_project_assignment_rule_active
  ON project_assignment_rule (active, priority);