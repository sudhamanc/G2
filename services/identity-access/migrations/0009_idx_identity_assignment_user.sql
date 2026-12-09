-- 0009 — async index on identity_customer_assignment (user_id filter; the
-- decision helper reads assignments by user). One DDL statement per file.
CREATE INDEX ASYNC idx_identity_assignment_user ON identity_customer_assignment (user_id);