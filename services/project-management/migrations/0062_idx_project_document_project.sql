-- add-project-documents-and-notes (task 2.1): the project collection filter
-- (GET /document?customerProjectId= and the status query's project-scope read).
CREATE INDEX ASYNC project_document_project_idx ON project_document (customer_project_id);
