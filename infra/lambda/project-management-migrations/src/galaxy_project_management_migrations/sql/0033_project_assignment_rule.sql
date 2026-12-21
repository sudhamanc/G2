-- 0033 (M05) — rule-based automatic assignment (design › Data model › M05,
-- D3). The condition grammar stays deliberately minimal (proposal assumption):
-- one required typed column customer_external_id (the promotion rule — jsonb
-- is not indexable and the grammar is not a query engine); future attributes
-- are additive typed columns. The unique priority is the deterministic
-- first-match order. Maintained through the API (DSQL configuration —
-- effective for subsequent projects, no redeploy).
CREATE TABLE project_assignment_rule (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  priority              integer NOT NULL,
  customer_external_id  text NOT NULL,
  target_user_id        text NOT NULL,
  active                boolean NOT NULL DEFAULT true,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_assignment_rule_priority UNIQUE (priority)
);