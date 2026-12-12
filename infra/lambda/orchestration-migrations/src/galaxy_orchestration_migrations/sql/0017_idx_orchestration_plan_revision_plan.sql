-- 0017_idx_orchestration_plan_revision_plan.sql — async index on the revision history by plan
CREATE INDEX ASYNC orchestration_plan_revision_plan_idx
ON orchestration_plan_revision (plan_id, generation);
