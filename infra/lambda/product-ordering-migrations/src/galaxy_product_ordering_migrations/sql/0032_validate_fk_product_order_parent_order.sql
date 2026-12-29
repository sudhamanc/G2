-- 0032 — async validation of the parent-order foreign key constraint
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). ``ALTER TABLE ASYNC name VALIDATE CONSTRAINT name``
-- (0019 precedent). Existing rows have NULL parent_order_id and pass the FK,
-- so validation succeeds. One DDL statement per file.
ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT fk_product_order_parent_order;
