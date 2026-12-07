-- 0005_service_order_revision.sql — the revision traceability + the post-PONR
-- report (design §2, D10). ``revision_order_id`` is the revision product
-- order id (cross-component, text); ``outcome`` is ``updated`` (pre-PONR
-- work updated in place) or ``reported`` (some or all affected items past
-- PONR, **not** modified). ``details`` holds the per-item diff outcome. The
-- unique constraint's leading column serves the service-order→revisions
-- lookup; an async index on ``revision_order_id`` serves the
-- revision→service-order lookup (the contract's ``DecompositionRun``
-- assembly).
CREATE TABLE service_order_revision (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id   uuid NOT NULL REFERENCES service_order(id),
  revision_order_id  text NOT NULL,
  outcome            text NOT NULL,
  details            jsonb,
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_service_order_revision
    UNIQUE (service_order_id, revision_order_id),
  CONSTRAINT ck_service_order_revision_outcome
    CHECK (outcome IN ('updated', 'reported'))
);