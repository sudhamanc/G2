-- 0135 — async validation of the project_milestone.derived_status CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0134) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_milestone VALIDATE CONSTRAINT ck_project_milestone_derived_status;
