-- 0037 — async validation of the orchestration_plan_item.sla_basis_source
-- CHECK (add-four-date-model, design › orchestration DDL). DSQL validates the
-- NOT VALID constraint (0036) as a job; NULL legacy rows pass. One DDL
-- statement per file.
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_sla_basis_source;
