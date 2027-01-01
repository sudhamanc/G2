-- 0021 — reverse lookup: which groups cover a customer (target checks/diagnosis).
CREATE INDEX ASYNC idx_identity_user_group_customer_customer ON identity_user_group_customer (customer_key);
