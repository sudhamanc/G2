-- add-project-documents-and-notes (task 2.2; design › Data model / D6): the
-- immutable notes — exactly one target level (project, site or order; at most
-- one of site/order), author from the verified JWT sub, never caller-supplied.
-- The text length cap (1..4000) mirrors the contract's NoteCreate.text.
CREATE TABLE project_note (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  text                text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 4000),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  order_id            uuid,
  author              text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_note_scope CHECK (site_id IS NULL OR order_id IS NULL)
);
