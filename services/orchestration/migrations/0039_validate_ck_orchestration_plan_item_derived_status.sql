-- 0039 — async validation of the orchestration_plan_item.derived_status
-- CHECK (add-four-date-model, design › orchestration DDL). DSQL validates the
-- NOT VALID constraint (0038) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_derived_status;
