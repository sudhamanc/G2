-- 0138 — async validation of the project_site.sla_basis_source CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0137) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_site VALIDATE CONSTRAINT ck_project_site_sla_basis_source;
