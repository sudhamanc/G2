-- 0168 — ck_project_assignment_rule_one_target (design › D8, Global
-- constraints › Assignment rules with group targets): exactly one of
-- target_user_id or target_group_id is set. The two-column CHECK is added NOT
-- VALID (applies to new writes immediately); the delivered rules all carry
-- target_user_id with a NULL target_group_id, so async validation (0169)
-- succeeds. One DDL statement per file (DSQL rule 9).
ALTER TABLE project_assignment_rule
  ADD CONSTRAINT ck_project_assignment_rule_one_target
  CHECK ((target_user_id IS NOT NULL AND target_group_id IS NULL) OR (target_user_id IS NULL AND target_group_id IS NOT NULL)) NOT VALID;
