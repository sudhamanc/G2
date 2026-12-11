-- 0026 — the status-report table (design §2, D5). Insert-only: the instance
-- is immutable; the only write path is the idempotent export_key set on
-- first export (the conditional UPDATE … WHERE export_key IS NULL OR
-- export_key = %s — effect-free by construction). generated_at is typed and
-- indexed for the newest-first list; snapshot is the opaque report body
-- (jsonb, never filtered on); created_by from the verified JWT sub (R3).
CREATE TABLE project_status_report (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  generated_at        timestamptz NOT NULL DEFAULT now(),
  snapshot            jsonb NOT NULL,
  export_key          text,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now()
);
