-- 0001_orchestration_plan.sql — one row per service order (design › Data
-- model). ``state`` is a typed column (the collection filter) with a text +
-- CHECK enum (DSQL has no CREATE TYPE). ``generation`` is the revision
-- generation counter (m-1100); ``jeopardy`` is the rolled-up flag;
-- ``hold_reason`` / ``cancellation_ref`` / ``last_applied_revision_ref`` are
-- typed columns (the revision-dedupe guard). **One plan per service order**
-- is the plain ``UNIQUE (service_order_id)`` constraint (m-1119 — deliberately
-- NOT the HLD's partial unique index: one plan per service order,
-- unconditionally; a cancelled service order is never re-planned and
-- revisions increment ``generation`` on the same plan). The runtime guards
-- (event dedupe + the sync trigger's service-order key) are the primary
-- defense; the constraint is the backstop.
CREATE TABLE IF NOT EXISTS orchestration_plan (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id          text NOT NULL,
  product_order_id          text NOT NULL,
  state                     text NOT NULL DEFAULT 'active'
    CHECK (state IN ('active','hold','completed','partial','failed','cancelling','cancelled')),
  generation                integer NOT NULL DEFAULT 1,
  jeopardy                  boolean NOT NULL DEFAULT false,
  hold_reason               text,
  cancellation_ref          text,
  last_applied_revision_ref text,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT orchestration_plan_service_order_uk UNIQUE (service_order_id)
);