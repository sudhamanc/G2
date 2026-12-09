-- 0006_identity_demo_customer.sql — seeded customer registry (validates
-- assignment targets). One DDL statement per file (DSQL rule 9).
CREATE TABLE identity_demo_customer (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_key text NOT NULL UNIQUE,       -- e.g. 'customer-a'
  name         text NOT NULL
);