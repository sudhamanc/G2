-- 0003 — model_registry_audit (design §2). The append-only mutation trail,
-- written in the same transaction as the change it records (D10).
-- ``changed_fields`` is jsonb ([{field, oldValue, newValue}]) — opaque,
-- **never indexed** (DSQL rule 5); every filtered/sorted field (created_at,
-- target_type, target_id, action) is a typed column. Enums are text + CHECK.
CREATE TABLE model_registry_audit (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  actor          text NOT NULL,
  actor_kind     text NOT NULL,
  action         text NOT NULL,
  target_type    text NOT NULL,
  target_id      text NOT NULL,
  target_name    text,
  changed_fields jsonb,
  correlation_id text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_model_registry_audit_actor_kind CHECK (actor_kind IN ('user', 'client')),
  CONSTRAINT ck_model_registry_audit_target_type CHECK (target_type IN ('modelProfile', 'agentModelBinding'))
);
