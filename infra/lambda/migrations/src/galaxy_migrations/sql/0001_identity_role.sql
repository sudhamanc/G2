-- 0001_identity_role.sql — roles (TMF672 role; 1:1 with Cognito groups).
-- One DDL statement per file (DSQL rule 9); uuid PK via gen_random_uuid().
CREATE TABLE identity_role (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL UNIQUE,
  description text,
  is_system   boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);