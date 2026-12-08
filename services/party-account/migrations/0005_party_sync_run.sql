-- 0005_party_sync_run.sql — the failure-isolation ledger (design §2).
-- sync_trigger (the column name avoids the SQL trigger keyword; the API field
-- is trigger) and status are text + CHECK enums; counts is opaque jsonb
-- (never filtered on).
CREATE TABLE party_sync_run (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  sync_trigger   text NOT NULL,
  scope          text NOT NULL,
  status         text NOT NULL DEFAULT 'running',
  reason         text,
  counts         jsonb,
  correlation_id text,
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  CONSTRAINT ck_party_sync_run_sync_trigger CHECK (sync_trigger IN ('scheduled', 'onDemand')),
  CONSTRAINT ck_party_sync_run_status CHECK (status IN ('running', 'completed', 'failed'))
);
