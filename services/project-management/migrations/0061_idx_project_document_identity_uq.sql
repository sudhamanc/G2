-- add-project-documents-and-notes (task 2.1; design › Data model): the
-- versioning invariant — one header per (name_key, document_type, project,
-- scope). A concurrent same-identity insert takes the unique violation and the
-- OCC retry makes the loser version N+1 (HLD D2).
CREATE UNIQUE INDEX ASYNC project_document_identity_idx
  ON project_document (name_key, document_type, customer_project_id, scope_key);
