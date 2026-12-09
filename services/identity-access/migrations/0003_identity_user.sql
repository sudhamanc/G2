-- 0003_identity_user.sql — directory status mirror (user_id is the Cognito sub).
-- One DDL statement per file (DSQL rule 9); enum as text + CHECK (no CREATE TYPE).
CREATE TABLE identity_user (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     text NOT NULL UNIQUE,        -- Cognito sub
  email       text,
  status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);