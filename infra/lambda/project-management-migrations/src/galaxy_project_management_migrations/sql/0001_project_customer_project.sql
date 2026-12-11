-- 0001 — the customer-project table (design §2). ``customer_external_id`` is
-- the typed PM-scoping key (every filter/sort field promoted to a typed
-- column, DSQL rule 5); the partial unique index enforcing D2 (one active
-- event-fed project per customer) lands in 0009.
CREATE TABLE project_customer_project (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_external_id text NOT NULL,
  name                 text NOT NULL,
  description          text,
  state                text NOT NULL DEFAULT 'active',
  source               text NOT NULL DEFAULT 'orderFeed',
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_customer_project_state CHECK (state IN ('active', 'closed')),
  CONSTRAINT ck_project_customer_project_source CHECK (source IN ('orderFeed', 'manual'))
);
