-- 0033 — async validation of the order_classification CHECK constraint
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). The DSQL-supported grammar places ASYNC before the
-- table name: ``ALTER TABLE ASYNC name VALIDATE CONSTRAINT name`` (0019
-- precedent). Existing rows are NULL and pass the CHECK, so validation
-- succeeds. One DDL statement per file.
ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT ck_product_order_classification;
