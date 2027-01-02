-- 0160 — project_customer_project.owner_group_id (assign-projects-through-
-- user-groups, design › D1, Data model): the nullable user-group owner beside
-- the delivered person owner owner_user_id. Plain ADD COLUMN — DSQL rejects
-- NOT NULL/DEFAULT and any inline constraint on ADD COLUMN (SQLSTATE 0A000),
-- so the one-owner CHECK is added NOT VALID in 0161 and validated by 0162.
-- No cross-component FK (same convention as owner_user_id); group existence
-- is checked through galaxy_common.directory. One DDL statement per file.
ALTER TABLE project_customer_project ADD COLUMN owner_group_id uuid;
