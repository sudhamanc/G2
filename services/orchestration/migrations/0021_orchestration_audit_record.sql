-- 0021_orchestration_audit_record.sql — the immutable entity audit trail
-- (add-entity-audit-trail, design › Data model / D1 / ADR-0021). One
-- append-only row per audited plan / plan-item change, inserted in the SAME
-- DSQL transaction as the state change it describes (the trail can never
-- lag or skip a change). ``entity_type`` / ``action`` / ``actor_type`` are
-- text + CHECK enums (DSQL has no CREATE TYPE); the action CHECK carries the
-- 12-value orchestration vocabulary INCLUDING ``cancel`` (the LLD's one
-- refinement over D7 — the delivered fourth fallout action is audited, not
-- silent). ``order_id`` is a typed TEXT column mirroring
-- ``orchestration_plan_item.product_order_id`` (text there) — the join key
-- the spec'd order-filtered history rides (0023). ``old_values`` /
-- ``new_values`` / ``context`` are opaque jsonb, never filtered or indexed
-- (DSQL rule 5). **No foreign keys** (design › Data model): the table must
-- stay independently appendable and DSQL FK violations are non-retryable —
-- the trail must never fail a state change for a referential reason.
CREATE TABLE IF NOT EXISTS orchestration_audit_record (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type     text NOT NULL CHECK (entity_type IN ('plan','planItem')),
  entity_id       text NOT NULL,
  order_id        text,
  action          text NOT NULL CHECK (action IN ('stateChange','retry','skip','compensate','cancel','jeopardyRaised','jeopardyCleared','revisionUntouched','revisionAdded','revisionAmended','revisionCancelled','revisionRejected')),
  actor_id        text NOT NULL,
  actor_type      text NOT NULL CHECK (actor_type IN ('human','system','agent')),
  correlation_id  text NOT NULL,
  old_values      jsonb NOT NULL DEFAULT '{}',
  new_values      jsonb NOT NULL DEFAULT '{}',
  context         jsonb NOT NULL DEFAULT '{}',
  recorded_at     timestamptz NOT NULL DEFAULT now()
);