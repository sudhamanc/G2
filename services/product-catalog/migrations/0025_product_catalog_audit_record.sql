-- 0025 — immutable audit records (ADR-0021 shape + environment; NO order_id —
-- catalogs have no orders). Append-only: no update/delete route, no DML path,
-- no inbound FK (design › Security and IAM). The entity_type / action /
-- actor_type / environment enums are text + CHECK (DSQL has no CREATE TYPE);
-- old_values / new_values / context are jsonb and are NEVER filtered or indexed
-- on (DSQL rule 5). One DDL statement per file (DSQL rule 9).
CREATE TABLE product_catalog_audit_record (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type    text NOT NULL
                   CHECK (entity_type IN ('productSpecification', 'promotionRequest')),
  entity_id      text NOT NULL,
  action         text NOT NULL
                   CHECK (action IN ('created', 'updated', 'lifecycleTransition', 'deleted',
                                     'expiryRetired', 'promotionCreated', 'promotionApproved',
                                     'promotionRejected', 'promotionCancelled',
                                     'promotionApplied', 'promotionRolledBack')),
  actor_id       text NOT NULL,
  actor_type     text NOT NULL CHECK (actor_type IN ('human', 'system', 'agent')),
  environment    text NOT NULL CHECK (environment IN ('dev', 'test', 'prod')),
  correlation_id text NOT NULL,
  old_values     jsonb NOT NULL DEFAULT '{}'::jsonb,
  new_values     jsonb NOT NULL DEFAULT '{}'::jsonb,
  context        jsonb NOT NULL DEFAULT '{}'::jsonb,
  recorded_at    timestamptz NOT NULL DEFAULT now()
);
