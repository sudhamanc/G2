-- 0012 — async index on identity_demo_customer_record (customer_key: the PM
-- row-filtering key). One DDL statement per file (DSQL rule 9).
CREATE INDEX ASYNC idx_identity_demo_record_customer ON identity_demo_customer_record (customer_key);