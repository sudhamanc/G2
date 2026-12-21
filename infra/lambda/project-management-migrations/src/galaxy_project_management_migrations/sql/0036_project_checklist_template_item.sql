-- 0036 (M08) — the checklist template item (design › Data model › M08, D5/D7/
-- D13). Items are immutable after create (recreate to change). item_key is
-- the reserved semantic key (e.g. 'customerAcceptance' — D7); default_owner_
-- user_id is the optional item owner for follow-ups. document_type_binding is
-- the RESERVED seam for #16 (D13) — it exists only in the schema and is never
-- read by this change.
CREATE TABLE project_checklist_template_item (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  template_id           uuid NOT NULL REFERENCES project_checklist_template(id),
  label                 text NOT NULL,
  mandatory             boolean NOT NULL DEFAULT false,
  item_key              text,
  default_owner_user_id text,
  document_type_binding text,
  position              integer NOT NULL DEFAULT 0
);