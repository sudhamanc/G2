-- 0003_decomposition_run.sql — the idempotency guard + the durable failure
-- report in one structure (design §2, D5). ``UNIQUE(product_order_id)`` is
-- the **cross-entry, cross-principal** guard: a revision is a new product
-- order with a new id, so it gets its own run row (``kind = 'revision'``,
-- ``referenced_product_order_id`` = the original). A duplicate trigger on
-- either entry resolves to the original run. Written only in the committed
-- transaction (D5/D6); a transient failure writes **nothing**.
CREATE TABLE decomposition_run (
  id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_order_id            text NOT NULL,
  kind                        text NOT NULL,
  status                      text NOT NULL,
  referenced_product_order_id text,
  service_order_id            uuid REFERENCES service_order(id),
  failure_report              jsonb,
  rule_versions_used          jsonb NOT NULL DEFAULT '[]'::jsonb,
  correlation_id              text NOT NULL,
  completed_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_decomposition_run_product_order UNIQUE (product_order_id),
  CONSTRAINT ck_decomposition_run_kind CHECK (kind IN ('create', 'revision')),
  CONSTRAINT ck_decomposition_run_status CHECK (status IN ('succeeded', 'failed'))
);