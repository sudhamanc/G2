-- 0032 (M04) — the append-only assignment history (design › Data model › M04,
-- D1). Every ownership change (claim/assign/transfer/rule) writes one row in
-- the same transaction as the conditional update. Append-only by grant (no
-- DELETE) and by code (no UPDATE/DELETE path). previous_owner_user_id is null
-- when the project was unassigned; owner_user_id is the new owner (every mode
-- sets one).
CREATE TABLE project_assignment_history (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id   uuid NOT NULL REFERENCES project_customer_project(id),
  previous_owner_user_id text,
  owner_user_id         text NOT NULL,
  mode                  text NOT NULL CHECK (mode IN ('claim', 'assign', 'transfer', 'rule')),
  actor_user_id         text NOT NULL,
  acted_at              timestamptz NOT NULL DEFAULT now()
);