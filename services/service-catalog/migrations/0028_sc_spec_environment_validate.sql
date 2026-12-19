-- 0028 — async validation job (the migration runner waits for VALIDATE jobs).
ALTER TABLE ASYNC service_catalog_spec VALIDATE CONSTRAINT ck_sc_spec_environment;
