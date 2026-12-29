-- 0130 — async validation of ck_project_site_release_state
-- (add-project-hierarchy-model, amended design › Data model, blocker D1).
-- ALTER TABLE ASYNC … VALIDATE CONSTRAINT validates the existing rows as a DSQL
-- job. It runs before the backfill (0132): existing rows are NULL and NULL
-- passes the CHECK (NULL IN (…) is UNKNOWN), mirroring the delivered
-- 0116/0117/0122 ordering. The constraint already applies to new writes (added
-- NOT VALID in 0128). One DDL statement per file (DSQL rule 9).
ALTER TABLE ASYNC project_site VALIDATE CONSTRAINT ck_project_site_release_state;
