-- 0014_create_adoption_batch.sql — one row per bulk-adoption batch
-- (add-installed-base-read-and-adopt design › Data model). The batch is the
-- rollup root of its adoption entries; ``idempotency_key`` UNIQUE NOT NULL is
-- the cross-entry, cross-principal resubmission guard (the delivered
-- inventory_update pattern). The counts are denormalized rollup columns — the
-- guarded rollup transaction recomputes them from the entry rows and writes
-- them with the state in one OCC-safe UPDATE. **No TTL** — batches are
-- audit-relevant.
CREATE TABLE adoption_batch (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key text NOT NULL,
  state           text NOT NULL DEFAULT 'accepted',
  entry_count     integer NOT NULL DEFAULT 0,
  adopted_count   integer NOT NULL DEFAULT 0,
  rejected_count  integer NOT NULL DEFAULT 0,
  failed_count    integer NOT NULL DEFAULT 0,
  dispatched_at   timestamptz,
  cancelled_at    timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_adoption_batch_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_adoption_batch_state CHECK (state IN
    ('accepted','inProgress','completed','partial','failed','cancelled')),
  CONSTRAINT ck_adoption_batch_counts CHECK (adopted_count + rejected_count
    + failed_count <= entry_count)
);
