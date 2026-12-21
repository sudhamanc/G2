-- 0037 (M09) — the per-project checklist instance (design › Data model › M09,
-- D5). One per project per kind (the unique index 0045/M17 doubles as the
-- lookup and the instantiation invariant); created in the project-creation
-- transaction from the selected template. template_id is the template the
-- instance was copied from (nullable — a template may be deleted later; the
-- instance keeps its copied items).
CREATE TABLE project_checklist (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  kind                text NOT NULL CHECK (kind IN ('handoff', 'closure')),
  template_id         uuid REFERENCES project_checklist_template(id),
  created_at          timestamptz NOT NULL DEFAULT now()
);