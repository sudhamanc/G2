-- 0030 (M02) — drop the delivered project_task status CHECK (prerequisite
-- for 0031/M03, which re-adds it extended with 'bypassed'). One DDL statement
-- per file (DSQL rule 9).
ALTER TABLE project_task DROP CONSTRAINT ck_project_task_status;