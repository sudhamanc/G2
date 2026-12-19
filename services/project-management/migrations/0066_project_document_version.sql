-- add-project-documents-and-notes (task 2.1; design › Data model): the
-- immutable version rows — never UPDATEd. ``UNIQUE (document_id, version)`` is
-- the second layer of the versioning invariant: even if a buggy retry computed
-- the same current_version twice, the duplicate version insert fails instead of
-- silently overwriting.
CREATE TABLE project_document_version (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id uuid NOT NULL REFERENCES project_document(id),
  version     integer NOT NULL CHECK (version >= 1),
  file_name   text NOT NULL,
  s3_key      text NOT NULL,
  mime_type   text NOT NULL,
  size_bytes  bigint NOT NULL CHECK (size_bytes >= 0),
  author      text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_document_version UNIQUE (document_id, version)
);
