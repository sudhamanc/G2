-- add-project-documents-and-notes (task 2.2): the site note filter.
CREATE INDEX ASYNC project_note_site_idx ON project_note (site_id);
