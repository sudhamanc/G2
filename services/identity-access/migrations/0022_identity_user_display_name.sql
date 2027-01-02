-- 0022 — identity_user.display_name (assign-projects-through-user-groups,
-- design › Data model › DSQL migrations — identity-access, after 0021; D7).
-- Additive, nullable, plain ADD COLUMN: DSQL rejects NOT NULL/DEFAULT and any
-- inline column constraint on ADD COLUMN (SQLSTATE 0A000). No writer in this
-- change (ADR-0055 decision 6): seeded users display by email, pm-noemail by
-- its identifier; tests write the column directly. One DDL statement per file.
ALTER TABLE identity_user ADD COLUMN display_name text;
