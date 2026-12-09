-- 0008 — the project task table (design §2, D9 — the RAID/task shape minus
-- ``ra_type``; status enum ``open | inProgress | completed``).
CREATE TABLE project_task (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  title               text NOT NULL,
  description         text,
  owner               text NOT NULL,
  status              text NOT NULL DEFAULT 'open',
  due_date            timestamptz,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_task_status CHECK (status IN ('open', 'inProgress', 'completed'))
);
