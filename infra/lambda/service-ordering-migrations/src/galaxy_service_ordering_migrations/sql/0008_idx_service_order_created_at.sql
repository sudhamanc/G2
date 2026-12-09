-- 0008 — async index on created_at (design §2; newest-first stable paging).
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_created_at_idx ON service_order (created_at);
