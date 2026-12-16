-- 0017_notification_outbox.sql — the transactional outbox, derived
-- statement-for-statement from py-common's OUTBOX_DDL with the table renamed
-- (the m-0027 resolution; the project_outbox / product_ordering_outbox
-- precedent). Rows are written in the SAME DSQL transaction as every
-- notification insert and state change; the shared sweeper recovers
-- unpublished rows (GALAXY_OUTBOX_TABLES registry entry — additive).
CREATE TABLE IF NOT EXISTS notification_outbox (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  aggregate_id text NOT NULL,
  event_type   text NOT NULL,
  payload      jsonb NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  published_at timestamptz
);