-- 0002 — the project site table (design §2, D6). ``site_code`` is the dedup
-- key (unique per project); ``place_ref`` is the opaque TMF place snapshot
-- (jsonb, never filtered on — DSQL rule 5).
CREATE TABLE project_site (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_code           text NOT NULL,
  site_name           text NOT NULL,
  place_ref           jsonb NOT NULL DEFAULT '{}'::jsonb,
  rolled_up_status    text NOT NULL DEFAULT 'pending',
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_site_code UNIQUE (customer_project_id, site_code)
);
