-- add-project-documents-and-notes (task 2.1): the type collection filter
-- (GET /document?documentType=).
CREATE INDEX ASYNC project_document_type_idx ON project_document (document_type);
