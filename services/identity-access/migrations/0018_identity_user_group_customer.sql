-- 0018 — the customers a group covers (customer_key references the identity
-- customer registry, the same registry customerAssignment validates against).
CREATE TABLE identity_user_group_customer (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id     uuid NOT NULL REFERENCES identity_user_group(id),
  customer_key text NOT NULL REFERENCES identity_demo_customer(customer_key),
  added_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_customer UNIQUE (group_id, customer_key)
);
