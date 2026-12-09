-- 0007_identity_demo_customer_record.sql — the customer-scoped demo collection.
-- One DDL statement per file (DSQL rule 9). payload is opaque jsonb and is
-- never filtered or sorted on (DSQL: jsonb is not indexable); the typed
-- customer_key column is the filter key.
CREATE TABLE identity_demo_customer_record (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_key text NOT NULL REFERENCES identity_demo_customer(customer_key),
  title        text NOT NULL,
  payload      jsonb,                      -- opaque synthetic data (not filtered on)
  created_at   timestamptz NOT NULL DEFAULT now()
);