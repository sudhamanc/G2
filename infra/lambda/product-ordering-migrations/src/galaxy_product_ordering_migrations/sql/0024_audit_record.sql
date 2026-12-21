-- 0024_audit_record.sql — the immutable entity audit trail
-- (add-entity-audit-trail, design › Data model / D1 / ADR-0021). One
-- append-only row per audited product-order / order-item change, inserted in
-- the SAME DSQL transaction as the state change it describes. ``entity_type``
-- / ``action`` / ``actor_type`` are text + CHECK enums (DSQL has no CREATE
-- TYPE). ``entity_id`` is the caller-facing business handle — an order's
-- ``external_id`` (the natural key, and the only identifier an intake-rejected
-- order ever has) or an item's ``item_key``; ``order_id`` is the order's
-- internal uuid (NULL only for reject-only entities). ``old_values`` /
-- ``new_values`` / ``context`` are opaque jsonb, never filtered or indexed
-- (DSQL rule 5). ``recorded_at`` is the sort key (newest first). **No foreign
-- keys** (design › Data model): a reject entry references an order that was
-- never stored, and DSQL FK violations are non-retryable — the trail must
-- never fail a state change for a referential reason. (Plain ``CREATE TABLE``
-- — the component convention; the ``schema_migrations`` ledger applies each
-- migration exactly once, so ``IF NOT EXISTS`` is redundant here.)
CREATE TABLE audit_record (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type     text NOT NULL CHECK (entity_type IN ('productOrder','productOrderItem')),
  entity_id       text NOT NULL,
  order_id        uuid,
  action          text NOT NULL CHECK (action IN ('create','update','stateChange','revise','reject')),
  actor_id        text NOT NULL,
  actor_type      text NOT NULL CHECK (actor_type IN ('human','system','agent')),
  correlation_id  text NOT NULL,
  old_values      jsonb NOT NULL DEFAULT '{}',
  new_values      jsonb NOT NULL DEFAULT '{}',
  context         jsonb NOT NULL DEFAULT '{}',
  recorded_at     timestamptz NOT NULL DEFAULT now()
);