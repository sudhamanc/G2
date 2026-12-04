-- 0005_identity_audit_entry.sql — append-only audit trail (by convention).
-- One DDL statement per file (DSQL rule 9); enums as text + CHECK.
CREATE TABLE identity_audit_entry (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  actor          text NOT NULL,
  actor_kind     text NOT NULL CHECK (actor_kind IN ('user', 'client')),
  action         text NOT NULL,
  target         text NOT NULL,
  outcome        text NOT NULL CHECK (outcome IN ('success', 'denied', 'failed')),
  correlation_id text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now()
);