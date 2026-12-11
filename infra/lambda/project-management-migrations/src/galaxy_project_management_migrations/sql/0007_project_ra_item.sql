-- 0007 — the RAID item table (design §2, D9). ``status`` is a typed CHECK
-- column (filtered on); ``transitions`` is the append-only audit log
-- (jsonb, never filtered on); ``site_id`` is a nullable FK (a RAID item
-- against a project or a site).
CREATE TABLE project_ra_item (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  ra_type             text NOT NULL,
  title               text NOT NULL,
  description         text,
  owner               text NOT NULL,
  status              text NOT NULL DEFAULT 'open',
  due_date            timestamptz,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_ra_item_type CHECK (ra_type IN ('risk', 'assumption', 'issue', 'dependency')),
  CONSTRAINT ck_project_ra_item_status CHECK (status IN ('open', 'inProgress', 'closed'))
);
