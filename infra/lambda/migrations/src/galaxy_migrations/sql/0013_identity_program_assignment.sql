-- 0013_identity_program_assignment.sql — supervision assignments (ADR-0024
-- D2, add-pm-assignment-and-checklists): one row per (program manager,
-- supervised PM) pair; the decision-time source of truth read by the shared
-- policy helper (supervisedPMs context + the assignedCustomers union). No FK
-- to identity_user (the delivered identity_customer_assignment sets no FK
-- either; target existence/role is validated by the handler through the
-- shared directory helper). One DDL statement per file (DSQL rule 9).
CREATE TABLE identity_program_assignment (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  program_manager_user_id  text NOT NULL,     -- Cognito sub (the program manager)
  project_manager_user_id  text NOT NULL,     -- Cognito sub (the supervised PM)
  assigned_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_program_assignment
    UNIQUE (program_manager_user_id, project_manager_user_id)
);