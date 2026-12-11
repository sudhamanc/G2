-- 0004 — the order↔site mapping (design §2, D6: an order covers one or more
-- sites from its place[]). Composite primary key; indexed by ``site_id``
-- (0013) for the per-site roll-up query.
CREATE TABLE project_order_site (
  order_project_id uuid NOT NULL REFERENCES project_order(id),
  site_id          uuid NOT NULL REFERENCES project_site(id),
  PRIMARY KEY (order_project_id, site_id)
);
