-- 0026 — the order classification column on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). Plain ``ADD COLUMN`` with no inline constraint:
-- DSQL rejects any inline column constraint on ``ADD COLUMN`` with SQLSTATE
-- 0A000 (``ALTER TABLE ADD COLUMN with constraint not supported``). The
-- six-value enum CHECK is added NOT VALID in 0029 and validated asynchronously
-- by 0031; existing rows are NULL (nullable column), so validation succeeds.
-- The classification is server-assigned at acceptance, never a create/patch
-- field.
ALTER TABLE product_order ADD COLUMN order_classification text;
