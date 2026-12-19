-- 0034 (M06) — the append-only task-action log (design › Data model › M06,
-- D4). Every recall/bypass/transfer writes one row in the same transaction as
-- the task change. Append-only by grant (no DELETE) and by code. The bypass
-- reason is mandatory at the domain layer (400 BypassReasonRequired before
-- the transaction); the column itself is nullable for the other actions.
CREATE TABLE project_task_action (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_task_id  uuid NOT NULL REFERENCES project_task(id),
  action           text NOT NULL CHECK (action IN ('recall', 'bypass', 'transfer')),
  actor_user_id    text NOT NULL,
  reason           text,
  previous_owner   text,
  new_owner        text,
  acted_at         timestamptz NOT NULL DEFAULT now()
);