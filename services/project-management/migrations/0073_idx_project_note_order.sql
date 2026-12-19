-- add-project-documents-and-notes (task 2.2): the order note filter.
CREATE INDEX ASYNC project_note_order_idx ON project_note (order_id);
