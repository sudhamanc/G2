-- 0041 — async validation of the orchestration_plan.lead_time_days CHECK
-- (add-four-date-model, design › orchestration DDL). DSQL validates the NOT
-- VALID constraint (0040) as a job; NULL legacy rows pass. One DDL statement
-- per file.
ALTER TABLE ASYNC orchestration_plan
  VALIDATE CONSTRAINT ck_orchestration_plan_lead_time_days;
