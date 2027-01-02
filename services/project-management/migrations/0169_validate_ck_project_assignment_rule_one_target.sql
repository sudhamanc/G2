-- 0169 — async validation of ck_project_assignment_rule_one_target (0168).
-- Existing rows carry target_user_id and a NULL target_group_id, so the
-- exactly-one predicate holds and the DSQL async validation job succeeds. One
-- DDL statement per file (DSQL rule 9).
ALTER TABLE ASYNC project_assignment_rule VALIDATE CONSTRAINT ck_project_assignment_rule_one_target;
