-- 0090_project_audit_record.sql — the immutable entity audit trail
-- (add-entity-audit-trail, design › Data model / D1 / ADR-0021; migration
-- range 0090–0114 per board m-1647). One append-only row per audited
-- project-site / task / RAID-item change, inserted in the SAME DSQL
-- transaction as the state change it describes. ``entity_type`` / ``action``
-- / ``actor_type`` are text + CHECK enums (DSQL has no CREATE TYPE).
-- ``entity_id`` is the entity's resource uuid (PM entities have no business
-- keys and the API exposes uuids). The ``order_id`` column is present but
-- **always NULL** — PM entities are not order-keyed (the milestone order refs
-- live in ``context``, m-1555 item 4); the D7 entity enum is unchanged.
-- ``old_values`` / ``new_values`` / ``context`` are opaque jsonb, never
-- filtered or indexed (DSQL rule 5). ``recorded_at`` is the sort key (newest
-- first). **No foreign keys** (design › Data model): the trail must stay
-- independently appendable and DSQL FK violations are non-retryable — the
-- trail must never fail a state change for a referential reason.
CREATE TABLE project_audit_record (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type     text NOT NULL CHECK (entity_type IN ('projectSite','projectTask','raItem')),
  entity_id       text NOT NULL,
  order_id        text,
  action          text NOT NULL CHECK (action IN ('create','update','stateChange')),
  actor_id        text NOT NULL,
  actor_type      text NOT NULL CHECK (actor_type IN ('human','system','agent')),
  correlation_id  text NOT NULL,
  old_values      jsonb NOT NULL DEFAULT '{}',
  new_values      jsonb NOT NULL DEFAULT '{}',
  context         jsonb NOT NULL DEFAULT '{}',
  recorded_at     timestamptz NOT NULL DEFAULT now()
);