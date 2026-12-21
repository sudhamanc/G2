-- add-project-documents-and-notes (task 2.1): the version-history browse
-- index (GET /document/{id}/versions — version ascending).
CREATE INDEX ASYNC project_document_version_document_idx
  ON project_document_version (document_id, version);
