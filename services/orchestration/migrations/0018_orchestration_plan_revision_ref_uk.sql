-- 0018_orchestration_plan_revision_ref_uk.sql — unique index: the revision-dedupe backstop (primary guard: orchestration_plan.last_applied_revision_ref)
CREATE UNIQUE INDEX ASYNC orchestration_plan_revision_ref_uk
ON orchestration_plan_revision (plan_id, revision_ref);
