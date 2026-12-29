-- 0125 — async validation of the project_order.lead_time_days CHECK
-- (add-four-date-model, design › project-management DDL). DSQL validates the
-- NOT VALID constraint (0124) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC project_order VALIDATE CONSTRAINT ck_project_order_lead_time_days;
