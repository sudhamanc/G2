-- 0038 (M10) — the checklist item (design › Data model › M10, D5). State
-- open|complete; completed rows are never overwritten (completions are
-- append-only in effect — a double completion is an idempotent no-op). The
-- item fields (label, mandatory, item_key, default owner) are COPIED from the
-- template item at instantiation, so template edits never touch instances
-- (D5). assigned_to_user_id is the optional item owner (follow-ups).
CREATE TABLE project_checklist_item (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_checklist_id uuid NOT NULL REFERENCES project_checklist(id),
  template_item_id     uuid REFERENCES project_checklist_template_item(id),
  item_key             text,
  label                text NOT NULL,
  mandatory            boolean NOT NULL DEFAULT false,
  state                text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'complete')),
  assigned_to_user_id  text,
  completed_by_user_id text,
  completed_at         timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now()
);