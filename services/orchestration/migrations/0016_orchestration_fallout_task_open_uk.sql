-- 0016_orchestration_fallout_task_open_uk.sql — genuinely partial unique index: one OPEN task per item (an item may gain a new task after a retry falls out again).
CREATE UNIQUE INDEX ASYNC orchestration_fallout_task_open_uk
ON orchestration_fallout_task (item_id) WHERE state = 'open';
