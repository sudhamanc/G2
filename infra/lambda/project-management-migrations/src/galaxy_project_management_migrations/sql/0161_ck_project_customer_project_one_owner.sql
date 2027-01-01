-- 0161 — ck_project_customer_project_one_owner (design › D1, Global
-- constraints › Ownership model and one-owner invariant): a project is owned
-- by at most one of a person or a user group — the two-column CHECK. Added
-- NOT VALID: the constraint applies to new writes immediately and existing
-- rows (owner_group_id NULL) are validated asynchronously by 0162. One DDL
-- statement per file (DSQL rule 9).
ALTER TABLE project_customer_project
  ADD CONSTRAINT ck_project_customer_project_one_owner
  CHECK (owner_user_id IS NULL OR owner_group_id IS NULL) NOT VALID;
