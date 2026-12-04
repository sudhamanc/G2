-- 0008 — async index on identity_user_role (role_id filter/join).
-- One DDL statement per file (DSQL rule 9); CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC idx_identity_user_role_role ON identity_user_role (role_id);