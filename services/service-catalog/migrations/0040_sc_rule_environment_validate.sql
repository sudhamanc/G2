-- 0040 — async validation job for the rule environment CHECK.
ALTER TABLE ASYNC service_catalog_rule VALIDATE CONSTRAINT ck_sc_rule_environment;
