-- 0031 — the six-value order classification CHECK on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). DSQL requires CHECK constraints added via ALTER
-- TABLE to use ``NOT VALID`` — and ``NOT VALID`` is a suffix AFTER the
-- constraint definition (m-2538). The constraint applies to new writes
-- immediately; existing rows are NULL (added nullable in 0028) and NULL
-- passes the CHECK (``NULL IN (…)`` is UNKNOWN), so the async validation in
-- 0033 always succeeds. One DDL statement per file.
ALTER TABLE product_order
  ADD CONSTRAINT ck_product_order_classification
  CHECK (order_classification IN (
    'umbrella', 'umbrellaRevision', 'child', 'childRevision',
    'transactional', 'transactionalRevision')) NOT VALID;
