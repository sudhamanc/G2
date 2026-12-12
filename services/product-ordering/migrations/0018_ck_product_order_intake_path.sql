-- 0018 — the intake_path CHECK enum on product_order (design › Data model;
-- task 1.1). Added NOT VALID (DSQL requires NOT VALID for ALTER TABLE ADD
-- CONSTRAINT); existing rows are NULL, which passes the CHECK. Validated
-- asynchronously by 0019 (ALTER TABLE ASYNC VALIDATE CONSTRAINT).
ALTER TABLE product_order
  ADD CONSTRAINT ck_product_order_intake_path
  CHECK (intake_path IN ('transactional', 'agreement')) NOT VALID;