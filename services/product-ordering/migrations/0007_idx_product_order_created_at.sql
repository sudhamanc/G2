-- 0007 — async index for newest-first stable paging (design §2).
CREATE INDEX ASYNC product_order_created_at_idx ON product_order (created_at);
