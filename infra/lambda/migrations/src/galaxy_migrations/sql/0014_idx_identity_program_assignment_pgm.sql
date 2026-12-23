-- 0014_idx_identity_program_assignment_pgm.sql — the helper's decision-time
-- read (add-pm-assignment-and-checklists): the supervised-PM lookup by the
-- program manager (galaxy_common.policy supervised_pm_ids). One DDL statement
-- per file (DSQL rule 9).
CREATE INDEX ASYNC idx_identity_program_assignment_pgm
  ON identity_program_assignment (program_manager_user_id);