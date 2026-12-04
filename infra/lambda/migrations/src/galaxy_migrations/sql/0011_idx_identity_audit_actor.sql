-- 0011 — async index on identity_audit_entry (actor filter). One DDL
-- statement per file (DSQL rule 9).
CREATE INDEX ASYNC idx_identity_audit_actor ON identity_audit_entry (actor);