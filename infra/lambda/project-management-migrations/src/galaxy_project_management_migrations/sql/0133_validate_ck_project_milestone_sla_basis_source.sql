-- 0133 — async validation of the project_milestone.sla_basis_source CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0132) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_milestone VALIDATE CONSTRAINT ck_project_milestone_sla_basis_source;
