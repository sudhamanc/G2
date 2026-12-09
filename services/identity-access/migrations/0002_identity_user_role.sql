-- 0002_identity_user_role.sql — role assignments (user_id is the Cognito sub).
-- One DDL statement per file (DSQL rule 9).
CREATE TABLE identity_user_role (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     text NOT NULL,               -- Cognito sub
  role_id     uuid NOT NULL REFERENCES identity_role(id),
  assigned_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_role UNIQUE (user_id, role_id)
);