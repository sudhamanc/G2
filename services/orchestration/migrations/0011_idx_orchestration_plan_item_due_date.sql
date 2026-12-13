-- 0011_idx_orchestration_plan_item_due_date.sql — async index on the due-date sort (the sweeper's jeopardy scan; ascending — m-0756: no DESC on index keys)
CREATE INDEX ASYNC orchestration_plan_item_due_date_idx
ON orchestration_plan_item (due_date);
