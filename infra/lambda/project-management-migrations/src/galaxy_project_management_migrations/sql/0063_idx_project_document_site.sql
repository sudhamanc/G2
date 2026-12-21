-- add-project-documents-and-notes (task 2.1): the site collection filter
-- (GET /document?siteId= and the status query's site-scope read).
CREATE INDEX ASYNC project_document_site_idx ON project_document (site_id);
