-- 0014 — async validation job (the migration runner waits for VALIDATE jobs,
-- design › Data model › Migration-runner note).
ALTER TABLE ASYNC product_specification VALIDATE CONSTRAINT ck_product_spec_environment;
