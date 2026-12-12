-- 0005_orchestration_order_status.sql — the roll-up projection (design ›
-- Data model): typed roll-up counters, never queried from durable
-- executions (D10). ``state`` is a text + CHECK enum over the plan states.
-- ``product_order_id`` is the primary key (one roll-up row per product
-- order); the roll-up is derived from the item rows, never accumulated on
-- the plan row (the OCC hot spot — design › Data model).
CREATE TABLE IF NOT EXISTS orchestration_order_status (
  product_order_id   text PRIMARY KEY,
  service_order_id   text NOT NULL,
  plan_id            uuid NOT NULL,
  state              text NOT NULL CHECK (state IN ('active','hold','completed','partial','failed','cancelling','cancelled')),
  jeopardy           boolean NOT NULL DEFAULT false,
  items_total        integer NOT NULL DEFAULT 0,
  items_completed    integer NOT NULL DEFAULT 0,
  items_running      integer NOT NULL DEFAULT 0,
  items_pending      integer NOT NULL DEFAULT 0,
  items_failed       integer NOT NULL DEFAULT 0,
  last_signal        text,
  last_reported_at   timestamptz,
  updated_at         timestamptz NOT NULL DEFAULT now()
);