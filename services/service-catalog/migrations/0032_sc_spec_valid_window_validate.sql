-- 0032 — async validation job for the window CHECK.
ALTER TABLE ASYNC service_catalog_spec VALIDATE CONSTRAINT ck_sc_spec_valid_window;
