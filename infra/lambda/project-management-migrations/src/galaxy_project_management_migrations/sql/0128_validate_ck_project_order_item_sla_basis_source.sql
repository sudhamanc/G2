-- 0128 — async validation of the project_order_item.sla_basis_source CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0127) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_order_item VALIDATE CONSTRAINT ck_project_order_item_sla_basis_source;
