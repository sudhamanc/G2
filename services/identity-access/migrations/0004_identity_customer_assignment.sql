-- 0004_identity_customer_assignment.sql — the Cedar scoping source of truth.
-- One DDL statement per file (DSQL rule 9). customer_key references
-- identity_demo_customer.customer_key (FK added with that table, 0006/0007
-- ordering keeps this migration independent).
CREATE TABLE identity_customer_assignment (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      text NOT NULL,              -- Cognito sub (the PM)
  customer_key text NOT NULL,              -- references identity_demo_customer.customer_key
  assigned_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_assignment UNIQUE (user_id, customer_key)
);