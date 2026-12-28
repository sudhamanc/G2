-- 0130 — async validation of the project_order_item.derived_status CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0129) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_order_item VALIDATE CONSTRAINT ck_project_order_item_derived_status;
