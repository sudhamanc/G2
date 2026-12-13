-- 0019 — async validation of the intake_path CHECK constraint (design ›
-- Data model; task 1.1). The DSQL-supported grammar places ASYNC before the
-- table name: ``ALTER TABLE ASYNC [IF EXISTS] [ONLY] name [*] VALIDATE
-- CONSTRAINT constraint_name`` (mirrors the hub's 0015). The statement
-- validates the existing rows against the new enum as a DSQL job; the
-- constraint already applies to new writes (added NOT VALID in 0018). One DDL
-- statement per file.
ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT ck_product_order_intake_path;