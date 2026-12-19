-- 0018 — async validation job for the window CHECK.
ALTER TABLE ASYNC product_specification VALIDATE CONSTRAINT ck_product_spec_valid_window;
