-- 0004_orchestration_plan_revision.sql — the auditable revision diffs
-- (design › Data model). ``outcome`` is a text + CHECK enum. ``diff`` and
-- ``rejection_report`` are opaque jsonb (never filtered on). The
-- ``(plan_id, revision_ref)`` unique index (0018) is the revision-dedupe
-- backstop; the primary guard is
-- ``orchestration_plan.last_applied_revision_ref`` (the coordinator compares
-- before diffing — a redelivered notification finds the ref already applied
-- and changes nothing).
CREATE TABLE IF NOT EXISTS orchestration_plan_revision (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id          uuid NOT NULL REFERENCES orchestration_plan (id),
  generation       integer NOT NULL,
  revision_ref     text NOT NULL,
  diff             jsonb NOT NULL,
  outcome          text NOT NULL CHECK (outcome IN ('applied','rejected')),
  rejection_report jsonb,
  created_at       timestamptz NOT NULL DEFAULT now()
);