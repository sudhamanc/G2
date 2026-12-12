-- 0019 — async validation of the intake_path CHECK constraint (design ›
-- Data model; task 1.1). ALTER TABLE ASYNC VALIDATE CONSTRAINT per DSQL (the
-- validate job is waited on by the migration runner's async-index detection).
ALTER TABLE product_order ASYNC VALIDATE CONSTRAINT ck_product_order_intake_path;