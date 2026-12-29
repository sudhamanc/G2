-- 0123 — project_rollout_group: rollout groups are sub-projects of a customer
-- project, with an optional own project manager and member sites
-- (add-project-hierarchy-model, design › Data model; ADR-0036). The group's own
-- PM must be an active project manager assigned to the project's customer —
-- validated at the domain layer. own_pm_user_id is nullable (an unmanaged group
-- is governed by the project's PM); the non-empty-name CHECK rejects blank and
-- whitespace-only names (length(btrim(name)) > 0 — review-focus item 2). One
-- DDL statement per file (DSQL rule 9).
CREATE TABLE project_rollout_group (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id  uuid NOT NULL REFERENCES project_customer_project(id),
  customer_external_id text NOT NULL,
  name                 text NOT NULL,
  own_pm_user_id       text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_rollout_group_name CHECK (length(btrim(name)) > 0)
);
