-- 0010 — async index: the "queryable by order and site" scenario (design §2).
CREATE INDEX ASYNC inventory_projection_order_site_idx
  ON inventory_projection (order_id, site_id);
