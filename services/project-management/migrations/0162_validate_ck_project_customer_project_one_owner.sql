-- 0162 — async validation of ck_project_customer_project_one_owner (0161).
-- Every existing row has owner_group_id NULL, so the one-owner predicate
-- holds and the DSQL async validation job succeeds. One DDL statement per
-- file.
ALTER TABLE ASYNC project_customer_project VALIDATE CONSTRAINT ck_project_customer_project_one_owner;
